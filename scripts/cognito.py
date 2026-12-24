"""People and tokens in dashyard's own Cognito user pool (a stack deployed with
`-c cognito=true`).

    task cognito-user -- ann@example.com --groups analysts,admins
    task cognito-token -- ann@example.com        # prints an ID token, e.g. for DASHYARD_TOKEN

The password comes from COGNITO_PASSWORD, or is asked for; it is never an argument. The
pool and client are read from the stack's outputs, or given with --pool and --client.
Both commands need AWS credentials that may administer the pool.
"""

import argparse
import getpass
import os
import sys

import boto3


def target(args) -> tuple[str, str]:
    if args.pool and args.client:
        return args.pool, args.client
    stack = boto3.client("cloudformation").describe_stacks(StackName=args.stack)["Stacks"][0]
    out = {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}
    if "UserPoolId" not in out:
        sys.exit(
            f"the stack '{args.stack}' has no user pool: it was not deployed with -c cognito=true"
        )
    return args.pool or out["UserPoolId"], args.client or out["UserPoolClientId"]


def password() -> str:
    return os.environ.get("COGNITO_PASSWORD") or getpass.getpass("Password: ")


def user(args) -> None:
    """Create the person if need be, set a permanent password, and put them in groups
    (created if they do not exist yet)."""
    pool, _ = target(args)
    idp = boto3.client("cognito-idp")
    try:
        idp.admin_create_user(
            UserPoolId=pool,
            Username=args.email,
            MessageAction="SUPPRESS",  # no invitation email: the password is set below
            UserAttributes=[
                {"Name": "email", "Value": args.email},
                {"Name": "email_verified", "Value": "true"},
            ],
        )
        print(f"created {args.email}")
    except idp.exceptions.UsernameExistsException:
        print(f"{args.email} already exists")
    if not args.keep_password:
        try:
            idp.admin_set_user_password(
                UserPoolId=pool, Username=args.email, Password=password(), Permanent=True
            )
        except idp.exceptions.InvalidPasswordException as e:
            sys.exit(f"password not accepted: {e.response['Error']['Message']}")
        print("password set")
    for group in [g.strip() for g in args.groups.split(",") if g.strip()]:
        try:
            idp.create_group(UserPoolId=pool, GroupName=group)
            print(f"created group {group}")
        except idp.exceptions.GroupExistsException:
            pass
        idp.admin_add_user_to_group(UserPoolId=pool, Username=args.email, GroupName=group)
        print(f"added to {group}")


def token(args) -> None:
    """Print an ID token for the person: what dashyard's API and `dashyard deploy` accept."""
    pool, client = target(args)
    idp = boto3.client("cognito-idp")
    try:
        result = idp.admin_initiate_auth(
            UserPoolId=pool,
            ClientId=client,
            AuthFlow="ADMIN_USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": args.email, "PASSWORD": password()},
        )
    except (idp.exceptions.NotAuthorizedException, idp.exceptions.UserNotFoundException):
        sys.exit("incorrect email or password")
    if "AuthenticationResult" not in result:
        sys.exit(f"sign-in needs another step first ({result.get('ChallengeName')})")
    print(result["AuthenticationResult"]["IdToken"])


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stack", default="dashyard")
    parser.add_argument("--pool", help="user pool id (default: the stack's)")
    parser.add_argument("--client", help="app client id (default: the stack's)")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("user", help="create a person, set their password, add to groups")
    add.add_argument("email")
    add.add_argument("--groups", default="", help="comma-separated")
    add.add_argument("--keep-password", action="store_true", help="only change groups")
    add.set_defaults(run=user)
    get = commands.add_parser("token", help="print an ID token for a person")
    get.add_argument("email")
    get.set_defaults(run=token)
    args = parser.parse_args(argv)
    args.run(args)


if __name__ == "__main__":
    main()
