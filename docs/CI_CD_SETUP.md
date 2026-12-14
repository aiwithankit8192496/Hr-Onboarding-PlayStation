# CI/CD Setup: HR Onboarding

GitHub Actions tests every pull request, and tests + builds + deploys every merge to `main`. Nothing
here was applied, pushed or run against AWS while writing it - see the end of this file for exactly
how to try the first run safely.

## Files this adds

```
.github/workflows/ci.yml          Pull requests: tests only (mocked AWS). No AWS access, ever.
.github/workflows/deploy.yml      Push to main: test, build, push, scan-gate, deploy hr then portal,
                                   roll back both on any failure after the images start changing.
.github/workflows/rollback.yml    Manual: point both functions at a tag you give it.
scripts/ci/deploy_function.sh     update-function-code + wait for LastUpdateStatus=Successful.
                                   Shared by deploy.yml and rollback.yml - a rollback is the same call.
scripts/ci/smoke_test.sh          Direct lambda:InvokeFunction with a GET /health event. No public URL.
scripts/ci/health-check-event.json  The event payload smoke_test.sh sends.
scripts/ci/check_tag_immutability.sh  Refuses to build unless the ECR repo is IMMUTABLE.
scripts/ci/check_scan_findings.sh Compares the new image's HIGH findings to the one live on hr-onboarding-hr.
docs/ci-cd-trust-policy.json      Who may assume the deploy role: only this repo, only the main branch.
docs/ci-cd-permissions-policy.json  What the deploy role may do: push to one ECR repo, update code on
                                   the two named functions (plus a read-only GetFunctionConfiguration,
                                   kept for safety even though deploy_function.sh's own polling loop
                                   only calls GetFunction today), nothing else.
docs/ecr-lifecycle-policy.json    Keeps the last 10 sha-xxxxxxx images. Not applied.
```

## What the pipeline does

**Every pull request** (`ci.yml`): installs the app and runs the full test suite (fully mocked - no
real AWS, no Bedrock, no network). No AWS credential is ever requested, so a pull request from a
fork has nothing to reach even if it wanted to.

**Every merge to `main`** (`deploy.yml`), in order, stopping at the first failure:
1. The same test run as above.
2. Build the image for `linux/arm64` (`--provenance=false --sbom=false`, matching how you've built
   it by hand) on a **native arm64 GitHub-hosted runner** - see Scaling and cost below for why.
3. Push it to ECR tagged `sha-<short commit id>` - a tag that can only ever be used once, because
   step 2 first checks the repository has image tag immutability **on** and refuses to build if not.
4. Wait for the new image's vulnerability scan and compare its HIGH-severity count to the image
   **currently live on `hr-onboarding-hr`**; stop if the new image is worse.
5. Record the image URI each function is running *right now* - before anything changes.
6. Update `hr-onboarding-hr`'s code only, wait for `Successful`, then invoke it directly with a
   `GET /health` event and check for a 200.
7. Only if that passed: do the same for `hr-onboarding-portal`.
8. If anything in 6 or 7 failed, both functions are put back on the image recorded in step 5, and
   the run is left marked failed.
9. Either way, a final check confirms both functions end up on the same image.

**Manual Rollback** (`rollback.yml`): give it an image tag that's already in ECR; it points both
functions at it (same script as above) and smoke-tests each. Only runs against `main` - the trust
policy's branch condition rejects the credential exchange from anywhere else.

Every step uses `update-function-code` only. Nothing in any workflow ever calls
`update-function-configuration`, so environment variables, memory, timeout, the role and each
function's start command are never touched by CI.

## What the admin must create (none of this was run)

**1. The OIDC provider** (skip if your account already has one for `token.actions.githubusercontent.com` -
it can be shared by other repos/roles):
- Console: IAM -> Identity providers -> Add provider -> OpenID Connect -> Provider URL
  `https://token.actions.githubusercontent.com` -> Audience `sts.amazonaws.com` -> let the console
  fetch the thumbprint -> Add provider. **This is the safer path** - it verifies the thumbprint itself.
- Or by CLI (verify the thumbprint against AWS's current docs first - don't take it on trust from
  any one source, this one included):
  ```
  aws iam create-open-id-connect-provider \
    --url https://token.actions.githubusercontent.com \
    --client-id-list sts.amazonaws.com \
    --thumbprint-list 6938fd4d98bab03faadb97b34396831e3780aea
  ```

**2. The role**, trusted only by this repo's `main` branch:
```
aws iam create-role --role-name hr-onboarding-ci-deploy \
  --assume-role-policy-document file://docs/ci-cd-trust-policy.json
aws iam put-role-policy --role-name hr-onboarding-ci-deploy \
  --policy-name hr-onboarding-ci-deploy --policy-document file://docs/ci-cd-permissions-policy.json
```
The role name must be exactly `hr-onboarding-ci-deploy` - the workflows hardcode
`arn:aws:iam::503869803380:role/hr-onboarding-ci-deploy`. If you'd rather name it differently, change
`OIDC_ROLE_ARN` in all three workflow files to match.

**3. ECR scan-on-push and tag immutability**, if not already set (step 4 and the build step above
depend on these; `deploy.yml` fails with a clear message, not silently, if either is missing):
```
aws ecr put-image-scanning-configuration --repository-name hr-onboarding --image-scanning-configuration scanOnPush=true
aws ecr put-image-tag-mutability --repository-name hr-onboarding --image-tag-mutability IMMUTABLE
```

**4. The ECR lifecycle rule** (optional, not applied - review `docs/ecr-lifecycle-policy.json` first):
```
aws ecr put-lifecycle-policy --repository-name hr-onboarding --lifecycle-policy-text file://docs/ecr-lifecycle-policy.json
```

## What you must set in GitHub

- **Settings -> Actions -> General -> Workflow permissions**: leave the default (read-only); no
  workflow here needs write access to the repo.
- **Settings -> Actions -> General -> Fork pull request workflows**: no change needed - `ci.yml` uses
  the plain `pull_request` trigger, which already runs with a read-only token and no secrets for forks.
- **No GitHub secrets to add.** OIDC means no AWS access key ever lives in GitHub.
- **Confirm your plan includes `ubuntu-24.04-arm` hosted runners** (GitHub Free public repos and
  Team/Enterprise private repos have these; a private repo on the Free plan may not - check
  Settings -> Actions -> Runners, or just try the first run and see).
- If you want `main` protected so only a reviewed pull request can trigger a deploy: **Settings ->
  Branches -> Branch protection rules** -> require a pull request before merging, require the `CI`
  check to pass. (Not required for the pipeline to work - a direct push to `main` deploys too, by design.)

## Smoke test, explained

Each function is invoked **directly** (`aws lambda invoke`, `lambda:InvokeFunction`) with a crafted
Lambda Function URL-style `GET /health` event (`scripts/ci/health-check-event.json`) and the response's
`statusCode` is checked for `200`. This creates no new public endpoint and goes nowhere near
CloudFront - so it cannot weaken the HR page's office-IP allow-list or the 12am-7am closure, both of
which are enforced at the CloudFront edge, a layer this smoke test never touches. `/health` is already
exempt from the HR app's own origin-secret check (`HrOriginGuard`), so no secret header is needed either.

**One timing note:** both functions are deliberately set to 0 reserved concurrency from 00:00 to 06:59
India time every night (your existing "hard off switch", Step 19 of the AWS guide). A deploy that runs
during that window will correctly fail its smoke test, since Lambda refuses to run the function at all
then - that's the switch working, not a pipeline bug. Merge during the day, or just re-run the workflow
after 7am IST.

## Scaling and cost (report only - nothing here was changed)

- **Memory 1024 MB, timeout 60s, architecture arm64** on both functions (unchanged).
- **No reserved concurrency is set on either function by default** - they share the account-level
  unreserved pool. A new AWS account is often capped at 10 concurrent executions **account-wide**,
  which would be the real ceiling on how far these two functions can scale, not anything in the
  function's own settings. Worth checking: Service Quotas -> AWS Lambda -> Concurrent executions.
- **The nightly schedule forces both functions to 0 concurrency from 00:00-06:59 IST** (see above) -
  this is an intentional, existing cap, not a scaling limit to "fix".
- **Build time and cost, arm64:** your own local builds this session (Docker Desktop on an x86_64
  laptop, emulating arm64) took roughly 3-4 minutes end to end, no-cache, including the push. A
  **native** `ubuntu-24.04-arm` GitHub-hosted runner should be noticeably faster for the same
  Dockerfile - there's no emulation tax for compiling the native wheels (`pyarrow`, `pillow`,
  `pypdfium2`) this image installs twice (once per build stage) - a reasonable estimate is somewhere
  in the 1.5-3 minute range, but that's an estimate from local numbers, not a measurement of GitHub's
  own runners. On cost: GitHub's published 2026 per-minute rate for a standard 2-core Linux arm64
  runner is lower than the equivalent x64 rate (public reporting puts it at roughly $0.005/minute
  arm64 vs $0.006/minute x64, both including GitHub's per-minute platform charge) - so the native
  arm64 runner used here is both faster (no emulation) and slightly cheaper per minute than running
  x64 + QEMU emulation would have been. Treat the exact current rate as approximate and check GitHub's
  own Actions billing page for the number that actually applies to your plan before budgeting against it.

## Testing the first run safely

1. Do steps 1-3 above (OIDC provider, role, ECR scanning + immutability) first - without them,
   `deploy.yml` fails fast at the build step with a clear message, nothing partially applied.
2. Open a small, low-risk pull request (a comment change is enough) to confirm `ci.yml` runs and
   passes with no AWS access requested at all.
3. Merge a small change to `main` **during the day (7am-midnight IST)** and watch `deploy.yml`:
   confirm `build-and-push` lands a new `sha-xxxxxxx` tag in ECR, `scan-gate` passes, `hr-onboarding-hr`
   updates and its smoke test passes, then the same for `hr-onboarding-portal`, then `verify-same-tag`
   confirms both match.
4. To rehearse the failure path once, intentionally break something after `record-current` would
   succeed (for example, temporarily point `HR_FUNCTION` in `deploy.yml` at a function name that
   doesn't exist, in a throwaway branch you merge and then revert) and confirm `rollback-on-failure`
   runs and both functions end back on their old image, with the run still marked failed.
5. Try `rollback.yml` once by hand (Actions -> Rollback -> Run workflow, branch `main`, give it the
   tag from step 3) to confirm it works before you ever need it for real.
