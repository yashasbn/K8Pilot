"""Check effective permissions of the two service accounts in CI's disposable kind cluster."""

from kubernetes import client, config

IDENTITY_NAMESPACE = "k8pilot-rbac-test"
WORKLOAD_NAMESPACE = "k8pilot-workloads"


def check(
    api: client.AuthorizationV1Api, account: str, namespace: str, verb: str, group: str, target: str, *, allow: bool
) -> None:
    resource, _, subresource = target.partition("/")
    review = client.V1SubjectAccessReview(
        spec=client.V1SubjectAccessReviewSpec(
            user=f"system:serviceaccount:{IDENTITY_NAMESPACE}:{account}",
            groups=["system:authenticated", "system:serviceaccounts", f"system:serviceaccounts:{IDENTITY_NAMESPACE}"],
            resource_attributes=client.V1ResourceAttributes(
                namespace=namespace, verb=verb, group=group, resource=resource, subresource=subresource or None
            ),
        )
    )
    status = api.create_subject_access_review(review, _request_timeout=(3, 10)).status
    if status.evaluation_error or status.allowed is not allow:
        raise RuntimeError(
            f"{account}: expected allowed={allow} for {verb} {group or 'core'}/{target} "
            f"in {namespace or 'cluster scope'}, got {status}"
        )


def main() -> None:
    config.load_kube_config()
    api = client.AuthorizationV1Api()
    for account in ("viewer", "operator"):
        for group, resources in (
            ("", ["namespaces", "nodes", "pods", "events", "services"]),
            ("apps", ["deployments", "replicasets", "statefulsets", "daemonsets"]),
            ("networking.k8s.io", ["ingresses"]),
            ("metrics.k8s.io", ["nodes", "pods"]),
        ):
            for resource in resources:
                check(api, account, "", "list", group, resource, allow=True)
        for resource in ("namespaces", "nodes"):
            check(api, account, "", "get", "", resource, allow=True)
        for group, resources in (
            ("", ["pods", "pods/log", "events", "services", "endpoints", "persistentvolumeclaims"]),
            ("apps", ["deployments", "statefulsets", "daemonsets"]),
            ("networking.k8s.io", ["ingresses"]),
        ):
            for resource in resources:
                check(api, account, "default", "get", group, resource, allow=True)

        for verb, group, target in (
            ("delete", "", "pods"),
            ("get", "", "replicationcontrollers"),
            ("get", "apps", "replicasets"),
            ("patch", "apps", "deployments"),
            ("patch", "apps", "deployments/scale"),
            ("patch", "apps", "statefulsets"),
            ("patch", "apps", "statefulsets/scale"),
            ("patch", "apps", "daemonsets"),
        ):
            check(api, account, WORKLOAD_NAMESPACE, verb, group, target, allow=account == "operator")
            check(api, account, "default", verb, group, target, allow=False)

        for verb, group, target in (
            ("get", "", "secrets"),
            ("list", "", "secrets"),
            ("get", "", "configmaps"),
            ("list", "", "configmaps"),
            ("create", "", "serviceaccounts/token"),
            ("get", "", "pods/exec"),
            ("create", "", "pods/exec"),
            ("create", "", "pods"),
            ("create", "apps", "deployments"),
            ("patch", "", "services"),
            ("patch", "networking.k8s.io", "ingresses"),
            ("delete", "", "persistentvolumeclaims"),
            ("create", "rbac.authorization.k8s.io", "rolebindings"),
        ):
            check(api, account, WORKLOAD_NAMESPACE, verb, group, target, allow=False)
        check(api, account, "", "delete", "", "namespaces", allow=False)
        print(f"{account}: cluster reads and namespace permission boundaries passed")


if __name__ == "__main__":
    main()
