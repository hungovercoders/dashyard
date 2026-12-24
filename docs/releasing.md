# Releasing dashyard

A release is a version number, an image anyone can pull from Amazon ECR Public, and a
GitHub release saying what changed.

**Status:** the workflow has never run. The checks it makes on the tag and the changelog
are tested; publishing needs the AWS set-up below, which only the owner can do.

## Set up, once

1. In ECR Public (region `us-east-1`), create a public repository called `dashyard`.
   Note the registry alias: the image will be `public.ecr.aws/<alias>/dashyard`.
2. Create an IAM role GitHub Actions can assume from this repository. Trust: GitHub's
   OIDC provider, limited to `repo:hungovercoders/dashyard:ref:refs/tags/v*`. Allowed:
   `ecr-public:GetAuthorizationToken` and `sts:GetServiceBearerToken` on `*`, and on
   that repository `ecr-public:BatchCheckLayerAvailability`, `InitiateLayerUpload`,
   `UploadLayerPart`, `CompleteLayerUpload`, `PutImage` and `DescribeImages`.
   (This list of permissions is from memory of ECR Public's documentation and has not
   been tried; expect to adjust it on the first run.)
3. In this repository's settings, under Actions variables, set `RELEASE_ROLE_ARN` and
   `ECR_PUBLIC_ALIAS`. No secrets are stored.

## Make a release

1. Set `version` in `pyproject.toml` and run `uv lock`.
2. Add a `## <version>` section to the top of `CHANGELOG.md`. Mark behaviour changes
   **Changed**, and say so under **State format** if stored records changed
   (see [upgrading](deploy-aws.md#upgrading)).
3. Merge that, then tag the merge commit `v<version>` and push the tag.

The workflow then runs lint and the tests on that commit, refuses if the tag and the
version disagree or the changelog has no section for it, builds the image on a base
image pinned by digest, pushes it, and creates the GitHub release with the changelog
section and the image's digest. It attaches `dashyard.template.json`, the template with
every option a parameter and that image, by digest, as its default (`task template`
writes the same file locally). A version already published is never replaced.

## What is not done yet

- The image is built for x86 only. Fargate also runs ARM, which is cheaper; the stack
  does not ask for it yet.
- The published image is built from the tested commit, but the tests run from source,
  not against the built image.
