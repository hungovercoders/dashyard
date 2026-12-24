# The timeout sidecar's image, copied into this account's own registry. Dashboard tasks in
# private subnets cannot reach a public registry, so the stack builds this and ECS pulls it
# through the ECR endpoint.
FROM public.ecr.aws/docker/library/busybox:stable
