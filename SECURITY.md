# Security policy

## Reporting a vulnerability

Please report it privately, not in a public issue: on this repository's **Security** tab,
choose **Report a vulnerability**. That opens a private advisory only the maintainers
can see. (If the button is not there, private reporting has not been switched on yet;
open an issue that says only that you have something to report, with no details.)

Say what you found, how to reproduce it, and what it lets someone do. You will get a
reply saying whether it is accepted and what happens next.

## What counts

Anything that lets someone reach a dashboard or data they should not: getting past
sign-in or group checks, one dashboard reading another's data or secrets, a container
getting more than its declared S3 locations, a repository deploying a dashboard it is not
listed for, or anything that widens what dashyard may do in the AWS account.

[docs/security.md](docs/security.md) says what dashyard is meant to guarantee, and what
it knowingly does not.

## Supported versions

Only the latest release.
