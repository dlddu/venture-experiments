#!/usr/bin/env python3
"""Checks and renders the experiments in this repository.

  experiments.py validate              every experiment: experiment.yaml and deploy/ follow the rules
  experiments.py scope <base> <head>   a PR touches one experiment; the platform or a removal needs a person
  experiments.py tags                  "name tag" per experiment; tag = git tree hash of app/
  experiments.py render <out-dir>      the platform manifests the cluster applies (deploy branch)

Every experiment lives in experiments/<name>/:
  experiment.yaml  name, hypothesis, public
  app/             Dockerfile and code; built into ghcr.io/dlddu/venture-experiments/<name>
  deploy/          kustomize; Deployments use `image: web`, a public experiment has Service `web` (port 80)

The platform (this script) gives each experiment a namespace exp-<name> with a quota, a network
policy and Pod Security "restricted", and applies its deploy/ as a service account that can only
touch that namespace. Experiment code never gets the cluster, other experiments or their secrets.
"""
import json
import os
import re
import subprocess
import sys

import yaml

# EXPERIMENTS_ROOT lets the base branch's copy of this script check a PR's tree.
ROOT = os.environ.get("EXPERIMENTS_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXP_DIR = os.path.join(ROOT, "experiments")
IMAGE = "ghcr.io/dlddu/venture-experiments"
DOMAIN = "dlddu.dev"
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,29}$")
# Hosts the platform or people use on the same domain.
RESERVED = {"www", "hooks", "api", "admin", "mail", "app", "status", "venture-loop"}
ALLOWED_KINDS = {"Deployment", "Service", "ConfigMap", "CronJob", "Job"}
# Where each workload kind keeps its pod spec, for the platform's patches.
POD_PATHS = [("Deployment", "/spec/template/spec"), ("Job", "/spec/template/spec"),
             ("CronJob", "/spec/jobTemplate/spec/template/spec")]


def fail(msg):
    print("::error::" + msg)
    return 1


def experiments():
    if not os.path.isdir(EXP_DIR):
        return []
    return sorted(d for d in os.listdir(EXP_DIR) if os.path.isdir(os.path.join(EXP_DIR, d)))


def kustomize(path):
    out = subprocess.run(["kustomize", "build", path], capture_output=True, text=True)
    if out.returncode != 0:
        raise ValueError("kustomize build failed: " + out.stderr.strip()[:500])
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def pod_spec(doc):
    kind = doc.get("kind")
    spec = doc.get("spec") or {}
    if kind in ("Deployment", "Job"):
        return (spec.get("template") or {}).get("spec") or {}
    if kind == "CronJob":
        return ((spec.get("jobTemplate") or {}).get("spec") or {}).get("template", {}).get("spec") or {}
    return None


def check_pod(where, spec):
    """Experiment pods run the experiment's own image and never touch secrets.

    Pod Security "restricted" and the namespace's admission policy enforce the same in the
    cluster; this gives the agent the answer before merge."""
    errs = []
    for c in (spec.get("initContainers") or []) + (spec.get("containers") or []):
        if c.get("image") != "web":
            errs.append(f"{where}: container {c.get('name')} must use `image: web` (the experiment's own build)")
        for e in c.get("env") or []:
            if "secretKeyRef" in (e.get("valueFrom") or {}):
                errs.append(f"{where}: env {e.get('name')} reads a Secret")
        for e in c.get("envFrom") or []:
            if "secretRef" in e:
                errs.append(f"{where}: envFrom reads a Secret")
    for v in spec.get("volumes") or []:
        if "secret" in v or "projected" in v:
            errs.append(f"{where}: volume {v.get('name')} mounts a Secret or token")
    for key in ("hostNetwork", "hostPID", "hostIPC", "serviceAccountName", "imagePullSecrets", "nodeName"):
        if key in spec:
            errs.append(f"{where}: {key} is set by the platform, not the experiment")
    return errs


def validate_one(name):
    base = os.path.join(EXP_DIR, name)
    errs = []
    if not NAME.match(name) or name in RESERVED:
        return [f"{name}: name must be lowercase letters, digits and -, at most 30, not {sorted(RESERVED)}"]
    try:
        meta = yaml.safe_load(open(os.path.join(base, "experiment.yaml"))) or {}
    except FileNotFoundError:
        return [f"{name}: experiment.yaml is missing"]
    if meta.get("name") != name:
        errs.append(f"{name}: experiment.yaml name must be {name!r}")
    if not str(meta.get("hypothesis") or "").strip():
        errs.append(f"{name}: experiment.yaml needs a hypothesis")
    if not isinstance(meta.get("public", False), bool):
        errs.append(f"{name}: public must be true or false")
    if not os.path.isfile(os.path.join(base, "app", "Dockerfile")):
        errs.append(f"{name}: app/Dockerfile is missing")
    try:
        docs = kustomize(os.path.join(base, "deploy"))
    except (ValueError, FileNotFoundError) as e:
        return errs + [f"{name}: deploy/: {e}"]
    services = set()
    for d in docs:
        kind, dname = d.get("kind"), (d.get("metadata") or {}).get("name")
        where = f"{name}: {kind}/{dname}"
        if kind not in ALLOWED_KINDS:
            errs.append(f"{where}: kind not allowed (allowed: {sorted(ALLOWED_KINDS)})")
            continue
        if (d.get("metadata") or {}).get("namespace"):
            errs.append(f"{where}: no namespace — the platform puts it in exp-{name}")
        if kind == "Service":
            services.add(dname)
            if (d.get("spec") or {}).get("type", "ClusterIP") != "ClusterIP":
                errs.append(f"{where}: only ClusterIP services")
        spec = pod_spec(d)
        if spec is not None:
            errs += check_pod(where, spec)
    if meta.get("public") and "web" not in services:
        errs.append(f"{name}: a public experiment needs Service `web` (port 80)")
    return errs


def cmd_validate():
    names = experiments()
    errs = []
    for n in names:
        errs += validate_one(n)
    for e in errs:
        print("::error::" + e)
    print(f"{len(names)} experiment(s), {len(errs)} problem(s)")
    return 1 if errs else 0


def cmd_scope(base, head):
    """One PR, one experiment. Anything outside experiments/ is the platform, and removing an
    experiment (deleting its experiment.yaml) takes its namespace with it: both need a
    person's review/manual-approval status (checked by the workflow)."""
    out = subprocess.run(["git", "diff", "--name-only", f"{base}...{head}"], capture_output=True, text=True, check=True)
    files = [f for f in out.stdout.split("\n") if f]
    touched = sorted({f.split("/")[1] for f in files if f.startswith("experiments/") and f.count("/") >= 2})
    platform = [f for f in files if not f.startswith("experiments/")]
    # --no-renames: a moved experiment.yaml is still gone from where the platform looks for it.
    gone = subprocess.run(["git", "diff", "--name-only", "--no-renames", "--diff-filter=D", f"{base}...{head}"],
                          capture_output=True, text=True, check=True)
    removed = sorted({f.split("/")[1] for f in gone.stdout.split("\n")
                      if f.startswith("experiments/") and f.count("/") == 2 and f.endswith("/experiment.yaml")})
    print(json.dumps({"experiments": touched, "platform_files": platform, "removed": removed}))
    if len(touched) > 1:
        return fail(f"one experiment per PR, this one touches {touched}")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a") as gh:
        gh.write(f"platform={'true' if platform else 'false'}\n")
        gh.write(f"removal={'true' if removed else 'false'}\n")
    return 0


def tree_hash(name):
    out = subprocess.run(["git", "rev-parse", f"HEAD:experiments/{name}/app"], capture_output=True, text=True, cwd=ROOT)
    if out.returncode != 0:
        raise SystemExit(f"{name}: app/ is not committed")
    return out.stdout.strip()


def cmd_tags():
    for n in experiments():
        print(n, tree_hash(n))
    return 0


def platform_docs(name, tag, public):
    ns = f"exp-{name}"
    lbl = {"venture-loop/experiment": name}
    docs = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns, "labels": {
            **lbl,
            "pod-security.kubernetes.io/enforce": "restricted",
            "pod-security.kubernetes.io/enforce-version": "latest"}}},
        {"apiVersion": "v1", "kind": "ResourceQuota", "metadata": {"name": "experiment", "namespace": ns}, "spec": {"hard": {
            "requests.cpu": "500m", "requests.memory": "512Mi", "limits.memory": "1Gi",
            "pods": "6", "services": "3", "configmaps": "10", "persistentvolumeclaims": "0",
            "services.loadbalancers": "0", "services.nodeports": "0"}}},
        {"apiVersion": "v1", "kind": "LimitRange", "metadata": {"name": "experiment", "namespace": ns}, "spec": {"limits": [{
            "type": "Container",
            "defaultRequest": {"cpu": "20m", "memory": "32Mi"},
            "default": {"memory": "128Mi"},
            "max": {"memory": "512Mi"}}]}},
        # Ingress only from Traefik; egress to DNS and the internet, never to the cluster,
        # the node network or the cloud metadata endpoint.
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": {"name": "experiment", "namespace": ns}, "spec": {
            "podSelector": {},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [{"from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "traefik"}}}]}],
            "egress": [
                {"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                         "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
                 "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]},
                {"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": [
                    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10"]}}]}]}},
        # Pulls the experiment's image. Pods can't read it: the admission policy refuses any
        # pod in an experiment namespace that mounts or reads a Secret.
        {"apiVersion": "external-secrets.io/v1", "kind": "ExternalSecret", "metadata": {"name": "ghcr", "namespace": ns}, "spec": {
            "refreshInterval": "1h",
            "secretStoreRef": {"kind": "ClusterSecretStore", "name": "parameter-store"},
            "target": {"name": "ghcr", "template": {"type": "kubernetes.io/dockerconfigjson"}},
            "dataFrom": [{"extract": {"key": "/flux-cd/ghcr"}}]}},
        # The identity that applies deploy/: this namespace only, these kinds only.
        {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": ns, "namespace": "venture-experiments"}},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": {"name": "experiment-deployer", "namespace": ns}, "rules": [
            {"apiGroups": [""], "resources": ["services", "configmaps"], "verbs": ["*"]},
            {"apiGroups": [""], "resources": ["pods", "events"], "verbs": ["get", "list", "watch"]},
            {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": ["*"]},
            {"apiGroups": ["apps"], "resources": ["replicasets"], "verbs": ["get", "list", "watch"]},
            {"apiGroups": ["batch"], "resources": ["jobs", "cronjobs"], "verbs": ["*"]}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": {"name": "experiment-deployer", "namespace": ns},
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "experiment-deployer"},
         "subjects": [{"kind": "ServiceAccount", "name": ns, "namespace": "venture-experiments"}]},
        # venture-loop's experiment.pause (emergency stop): list the Deployments
        # and scale them to zero. Nothing else in this namespace.
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": {"name": "venture-loop-pause", "namespace": ns}, "rules": [
            {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": ["get", "list"]},
            {"apiGroups": ["apps"], "resources": ["deployments/scale"], "verbs": ["get", "patch"]}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": {"name": "venture-loop-pause", "namespace": ns},
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "venture-loop-pause"},
         "subjects": [{"kind": "ServiceAccount", "name": "venture-loop", "namespace": "venture-loop"}]},
        {"apiVersion": "kustomize.toolkit.fluxcd.io/v1", "kind": "Kustomization", "metadata": {"name": ns, "namespace": "venture-experiments"}, "spec": {
            "interval": "10m",
            "timeout": "3m",
            "path": f"./experiments/{name}/deploy",
            "prune": True,
            "targetNamespace": ns,
            "serviceAccountName": ns,
            "sourceRef": {"kind": "GitRepository", "name": "venture-experiments"},
            "images": [{"name": "web", "newName": f"{IMAGE}/{name}", "newTag": tag}],
            "patches": [{"target": {"kind": kind}, "patch": json.dumps(
                [{"op": "add", "path": path + "/imagePullSecrets", "value": [{"name": "ghcr"}]},
                 {"op": "add", "path": path + "/automountServiceAccountToken", "value": False}])}
                for kind, path in POD_PATHS]}},
    ]
    if public:
        docs += [
            {"apiVersion": "traefik.io/v1alpha1", "kind": "Middleware", "metadata": {"name": "ratelimit", "namespace": ns},
             "spec": {"rateLimit": {"average": 20, "period": "1s", "burst": 50}}},
            {"apiVersion": "traefik.io/v1alpha1", "kind": "IngressRoute", "metadata": {"name": "web", "namespace": ns}, "spec": {
                "entryPoints": ["websecure"],
                "routes": [{"match": f"Host(`{name}.{DOMAIN}`)", "kind": "Rule",
                            "middlewares": [{"name": "waf", "namespace": "traefik"}, {"name": "ratelimit"}],
                            "services": [{"name": "web", "port": 80}]}],
                "tls": {"certResolver": "resolver"}}},
        ]
    return docs


# One policy for every experiment namespace: pods there never read or mount a Secret
# (imagePullSecrets is how the kubelet pulls; it does not reach the container).
GATEWAY_SA = "system:serviceaccount:venture-loop:venture-loop"


def pause_flux(names):
    """venture-loop's experiment.pause also suspends the experiment's Flux
    Kustomization, so Flux does not scale it back up: get/patch on the exp-*
    Kustomizations by name, and an admission policy that lets that patch change
    spec.suspend and nothing else (a changed path or service account would let
    the gateway apply anything as Flux)."""
    rules = []
    if names:
        rules = [{"apiGroups": ["kustomize.toolkit.fluxcd.io"], "resources": ["kustomizations"],
                  "resourceNames": [f"exp-{n}" for n in names], "verbs": ["get", "patch"]}]
    return [
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": {"name": "venture-loop-pause", "namespace": "venture-experiments"},
         "rules": rules},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": {"name": "venture-loop-pause", "namespace": "venture-experiments"},
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "venture-loop-pause"},
         "subjects": [{"kind": "ServiceAccount", "name": "venture-loop", "namespace": "venture-loop"}]},
        {"apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingAdmissionPolicy",
         "metadata": {"name": "venture-loop-pause-only-suspends"},
         "spec": {
             "failurePolicy": "Fail",
             "matchConstraints": {"resourceRules": [{"apiGroups": ["kustomize.toolkit.fluxcd.io"], "apiVersions": ["*"],
                                                     "operations": ["UPDATE"], "resources": ["kustomizations"]}]},
             "matchConditions": [{"name": "gateway", "expression": f"request.userInfo.username == '{GATEWAY_SA}'"}],
             "validations": [{
                 "expression": "object.spec.filter(k, k != 'suspend').all(k, k in oldObject.spec && object.spec[k] == oldObject.spec[k])"
                               " && oldObject.spec.filter(k, k != 'suspend').all(k, k in object.spec)",
                 "message": "venture-loop may only change spec.suspend of an experiment's Kustomization"}]}},
        {"apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingAdmissionPolicyBinding",
         "metadata": {"name": "venture-loop-pause-only-suspends"},
         "spec": {"policyName": "venture-loop-pause-only-suspends", "validationActions": ["Deny"]}},
    ]


ADMISSION = [
    {"apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingAdmissionPolicy",
     "metadata": {"name": "venture-experiments-no-secrets"},
     "spec": {
         "failurePolicy": "Fail",
         "matchConstraints": {
             "resourceRules": [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"], "resources": ["pods"]}],
             "namespaceSelector": {"matchExpressions": [{"key": "venture-loop/experiment", "operator": "Exists"}]}},
         "validations": [
             {"expression": "!has(object.spec.volumes) || object.spec.volumes.all(v, !has(v.secret) && !has(v.projected))",
              "message": "experiment pods may not mount Secrets or projected tokens"},
             {"expression": "object.spec.containers.all(c, (!has(c.envFrom) || c.envFrom.all(e, !has(e.secretRef))) && (!has(c.env) || c.env.all(e, !has(e.valueFrom) || !has(e.valueFrom.secretKeyRef))))",
              "message": "experiment pods may not read Secrets into env"},
             {"expression": "!has(object.spec.initContainers) || object.spec.initContainers.all(c, (!has(c.envFrom) || c.envFrom.all(e, !has(e.secretRef))) && (!has(c.env) || c.env.all(e, !has(e.valueFrom) || !has(e.valueFrom.secretKeyRef))))",
              "message": "experiment pods may not read Secrets into env"},
             {"expression": "has(object.spec.automountServiceAccountToken) && object.spec.automountServiceAccountToken == false",
              "message": "experiment pods run without a service account token"}]}},
    {"apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingAdmissionPolicyBinding",
     "metadata": {"name": "venture-experiments-no-secrets"},
     "spec": {"policyName": "venture-experiments-no-secrets", "validationActions": ["Deny"]}},
]


def cmd_render(out, source):
    os.makedirs(out, exist_ok=True)
    for f in os.listdir(out):
        if f.endswith(".yaml"):
            os.remove(os.path.join(out, f))
    names = experiments()
    head = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "platform", "namespace": "venture-experiments"},
            "data": {"source-commit": source, "experiments": ",".join(names)}}
    with open(os.path.join(out, "_platform.yaml"), "w") as fh:
        yaml.safe_dump_all([head] + ADMISSION + pause_flux(names), fh, sort_keys=False)
    for n in names:
        meta = yaml.safe_load(open(os.path.join(EXP_DIR, n, "experiment.yaml"))) or {}
        with open(os.path.join(out, f"{n}.yaml"), "w") as fh:
            yaml.safe_dump_all(platform_docs(n, tree_hash(n), bool(meta.get("public"))), fh, sort_keys=False)
    print(f"rendered {len(names)} experiment(s) into {out}")
    return 0


def main(argv):
    if argv[:1] == ["validate"]:
        return cmd_validate()
    if argv[:1] == ["scope"] and len(argv) == 3:
        return cmd_scope(argv[1], argv[2])
    if argv[:1] == ["tags"]:
        return cmd_tags()
    if argv[:1] == ["render"] and len(argv) in (2, 3):
        return cmd_render(argv[1], argv[2] if len(argv) == 3 else "")
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
