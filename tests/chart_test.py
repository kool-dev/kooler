"""Render both storage profiles and reject configurations that risk independent writers."""

import subprocess

import yaml

chart = "deploy/kooler"
subprocess.run(["helm", "lint", "--strict", chart], check=True)


def render(*args, version="1.32.0", reject=False):
    result = subprocess.run(
        ["helm", "template", "storage", chart, "--kube-version", version, *args],
        capture_output=True,
        check=False,
    )
    if reject:
        assert result.returncode, args
        return None
    assert result.returncode == 0, result.stderr
    subprocess.run(
        ["kubeconform", "-strict", "-summary", "-kubernetes-version", version],
        input=result.stdout,
        check=True,
    )
    docs = {obj["kind"]: obj["spec"] for obj in yaml.safe_load_all(result.stdout)}
    workload = docs["StatefulSet"]
    assert workload["replicas"] == 1
    assert docs["Service"]["selector"] == workload["selector"]["matchLabels"]
    assert docs["Service"]["type"] == "ClusterIP"
    pod = workload["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    for container in pod["containers"]:
        env = {v["name"]: v["value"] for v in container["env"]}
        assert (
            int(env["KOOLER_SHUTDOWN_SECONDS"]) < pod["terminationGracePeriodSeconds"]
        )
        assert container["securityContext"]["readOnlyRootFilesystem"]
    return docs, workload["volumeClaimTemplates"][0]["spec"], pod["containers"]


render()
small = ["-f", f"{chart}/values-small.yaml"]
replicated = ["-f", f"{chart}/values-replicated.yaml"]
docs, pvc, containers = render(*small)
assert pvc["accessModes"] == ["ReadWriteOnce"] and len(containers) == 1
assert "PodDisruptionBudget" not in docs
docs, pvc, containers = render(
    *replicated,
    "--set",
    "storageClass=block,maintenance=true,replication=true,encryptionSecret=test-key",
)
assert pvc["accessModes"] == ["ReadWriteOncePod"] and pvc["storageClassName"] == "block"
assert docs["PodDisruptionBudget"]["minAvailable"] == 1
assert {c["name"] for c in containers} == {"serve", "replicate", "maintain"}
render(*replicated, reject=True)
render(*replicated, "--set", "storageClass=block", version="1.28.0", reject=True)
for invalid in ["replicas=3", "workers=0", "workers=129", "storageMode=multiwriter"]:
    render("--set", invalid, reject=True)
print("Helm profiles and configuration rejection passed")
