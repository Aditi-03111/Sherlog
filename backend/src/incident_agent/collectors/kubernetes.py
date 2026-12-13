"""Kubernetes events / pod status collector."""

from __future__ import annotations

import os
import re
from urllib.parse import urlparse

from ..models import Evidence, EvidenceKind, Incident, Severity
from .base import Collector

#: Path present inside a pod when running with an in-cluster service account.
_INCLUSTER_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
_KNOWN_TARGET_SERVICES = (
    "payment-service",
    "payments",
    "checkout-worker",
    "checkout",
    "orders",
    "auth",
    "postgres",
    "redis",
    "api",
)


def _infer_edges_from_container_spec(
    caller: str,
    containers: list,
    annotations: dict,
    k8s_service_names: set[str],
) -> list[tuple[str, str]]:
    edges: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    caller_norm = caller.strip().lower()
    if not caller_norm:
        return edges

    def _add(target: str) -> None:
        t = target.strip().lower()
        if t and t != caller_norm and (caller_norm, t) not in seen:
            seen.add((caller_norm, t))
            edges.append((caller_norm, t))

    dep_ann = (annotations or {}).get("aegis.io/depends-on") or (annotations or {}).get("depends-on")
    if dep_ann:
        for part in str(dep_ann).split(","):
            _add(part)

    candidates = set(_KNOWN_TARGET_SERVICES) | {s.lower() for s in k8s_service_names}
    for container in containers or []:
        for env_var in getattr(container, "env", None) or []:
            ename = str(getattr(env_var, "name", "") or "").upper()
            evalue = str(getattr(env_var, "value", "") or "").strip()
            if not evalue:
                continue
            if not any(k in ename for k in ("URL", "URI", "HOST", "ADDR", "SERVICE", "DSN", "ENDPOINT")):
                continue
            parsed = urlparse(evalue if "://" in evalue else f"http://{evalue}")
            host = (parsed.hostname or "").lower()
            host_base = host.split(".")[0] if host else ""
            if host_base in candidates:
                _add(host_base)
                continue
            low_val = evalue.lower()
            for svc in candidates:
                if re.search(rf"(?<![a-z0-9-]){re.escape(svc)}(?![a-z0-9-])", low_val):
                    _add(svc)
    return edges


class KubernetesCollector(Collector):
    name = "kubernetes"

    def _in_cluster(self) -> bool:
        return os.path.isfile(_INCLUSTER_TOKEN_PATH)

    def available(self) -> bool:
        # Live mode requires either an explicit kubeconfig or in-cluster creds.
        return bool(self.settings.kubeconfig) or self._in_cluster()

    def _mock(self, incident: Incident) -> list[Evidence]:
        return [
            Evidence(
                source=self.name,
                kind=EvidenceKind.K8S_EVENT,
                summary="All pods Running; no CrashLoopBackOff detected.",
                severity=Severity.INFO,
                anomalous=False,
                raw={"running": 3, "crashloop": 0},
            ),
            Evidence(
                source=self.name,
                kind=EvidenceKind.K8S_EVENT,
                summary="Readiness probe latency elevated on api pods.",
                detail="Probe response times increased alongside request latency.",
                severity=Severity.MEDIUM,
                anomalous=True,
                raw={"probe": "readiness", "status": "slow"},
            ),
        ]

    def _collect_live(self, incident: Incident) -> list[Evidence]:
        from kubernetes import client, config  # lazy

        api_client = None
        if hasattr(client, "Configuration") and hasattr(client, "ApiClient"):
            try:
                cfg = client.Configuration()
                if self.settings.kubeconfig:
                    config.load_kube_config(
                        config_file=self.settings.kubeconfig,
                        client_configuration=cfg,
                    )
                else:
                    config.load_incluster_config(client_configuration=cfg)
                # The local fault fixture serves Kubernetes and Prometheus together.
                if (
                    self.settings.kubeconfig
                    and (self.settings.prometheus_url or "").startswith("http://127.0.0.1:")
                    and cfg.host.rstrip("/") + "/prometheus" == self.settings.prometheus_url
                ):
                    cfg.proxy = None
                api_client = client.ApiClient(configuration=cfg)
            except TypeError:
                api_client = None

        if api_client is None:
            if self.settings.kubeconfig:
                config.load_kube_config(config_file=self.settings.kubeconfig)
            else:
                config.load_incluster_config()

        def _make_api(api_cls):
            if api_client is not None:
                try:
                    return api_cls(api_client=api_client)
                except TypeError:
                    pass
            return api_cls()

        v1 = _make_api(client.CoreV1Api)
        namespace = incident.namespace or self.settings.k8s_namespace
        request_timeout = self.settings.collector_timeout_seconds
        pods_resp = v1.list_namespaced_pod(namespace=namespace, _request_timeout=request_timeout)
        all_pods = list(getattr(pods_resp, "items", []) or [])

        k8s_service_names: set[str] = set()
        k8s_edges: list[list[str]] = []
        seen_k8s_edges: set[tuple[str, str]] = set()
        try:
            svcs_resp = v1.list_namespaced_service(namespace=namespace, _request_timeout=request_timeout)
            for svc_obj in getattr(svcs_resp, "items", []) or []:
                smeta = getattr(svc_obj, "metadata", None)
                sname = str(getattr(smeta, "name", "") or "").strip()
                if sname:
                    k8s_service_names.add(sname)
                sann = getattr(smeta, "annotations", None) or {}
                dep_ann = sann.get("aegis.io/depends-on") or sann.get("depends-on")
                if dep_ann and sname:
                    for part in str(dep_ann).split(","):
                        t = part.strip().lower()
                        if t and t != sname.lower() and (sname.lower(), t) not in seen_k8s_edges:
                            seen_k8s_edges.add((sname.lower(), t))
                            k8s_edges.append([sname.lower(), t])
        except Exception:  # noqa: BLE001 - CoreV1 Service list optional under minimal pod-only RBAC
            pass

        for pod in all_pods:
            pmeta = getattr(pod, "metadata", None)
            plabels = getattr(pmeta, "labels", None) or {}
            pann = getattr(pmeta, "annotations", None) or {}
            psvc = (
                plabels.get("service")
                or plabels.get("app")
                or plabels.get("app.kubernetes.io/name")
                or str(getattr(pmeta, "name", "") or "")
            )
            pcontainers = getattr(getattr(pod, "spec", None), "containers", None) or []
            for src_svc, dst_svc in _infer_edges_from_container_spec(
                str(psvc), pcontainers, pann, k8s_service_names
            ):
                if (src_svc, dst_svc) not in seen_k8s_edges:
                    seen_k8s_edges.add((src_svc, dst_svc))
                    k8s_edges.append([src_svc, dst_svc])

        pods = all_pods
        if incident.service:
            svc = incident.service.lower()
            matched = [
                p for p in all_pods
                if svc in (p.metadata.name or "").lower()
                or svc in str(getattr(p.metadata, "labels", None) or {}).lower()
            ]
            if matched:
                pods = matched

        evidence: list[Evidence] = []
        crashloop = 0
        oom_killed = 0
        running = 0
        total_restarts = 0

        for pod in pods:
            pod_name = pod.metadata.name
            pod_labels = getattr(pod.metadata, "labels", None) or {}
            pod_service = (
                pod_labels.get("service")
                or pod_labels.get("app")
                or pod_labels.get("app.kubernetes.io/name")
                or incident.service
            )
            if getattr(pod.status, "phase", None) == "Running":
                running += 1

            for cs in getattr(pod.status, "container_statuses", None) or []:
                restarts = int(getattr(cs, "restart_count", 0) or 0)
                total_restarts += restarts

                waiting = getattr(getattr(cs, "state", None), "waiting", None)
                terminated = getattr(getattr(cs, "state", None), "terminated", None)
                last_term = getattr(getattr(cs, "last_state", None), "terminated", None)

                wait_reason = getattr(waiting, "reason", None)
                term_reason = getattr(terminated, "reason", None) or getattr(
                    last_term, "reason", None
                )
                exit_code = getattr(terminated, "exit_code", None)
                if exit_code is None:
                    exit_code = getattr(last_term, "exit_code", None)

                is_crashloop = wait_reason == "CrashLoopBackOff"
                is_oom = term_reason == "OOMKilled" or exit_code == 137
                is_bad_wait = bool(
                    wait_reason
                    and wait_reason
                    in {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError"}
                )

                if is_crashloop:
                    crashloop += 1
                if is_oom:
                    oom_killed += 1

                if is_oom or is_bad_wait or restarts >= 3:
                    reason = term_reason if is_oom else (wait_reason or term_reason or "Restarting")
                    log_tail = None
                    try:
                        log_tail = v1.read_namespaced_pod_log(
                            name=pod_name,
                            namespace=namespace,
                            container=cs.name,
                            tail_lines=15,
                            previous=True,
                            _request_timeout=request_timeout,
                        )
                    except Exception:  # noqa: BLE001
                        try:
                            log_tail = v1.read_namespaced_pod_log(
                                name=pod_name,
                                namespace=namespace,
                                container=cs.name,
                                tail_lines=15,
                                _request_timeout=request_timeout,
                            )
                        except Exception:  # noqa: BLE001
                            log_tail = None

                    sev = Severity.CRITICAL if (is_oom or is_crashloop) else Severity.HIGH
                    detail_parts = [
                        f"container={cs.name}",
                        f"reason={reason}",
                        f"restarts={restarts}",
                    ]
                    if exit_code is not None:
                        detail_parts.append(f"exit_code={exit_code}")
                    if log_tail:
                        snippet = "\n".join(str(log_tail).splitlines()[-6:])
                        detail_parts.append(f"logs:\n{snippet}")

                    evidence.append(
                        Evidence(
                            source=self.name,
                            kind=EvidenceKind.K8S_EVENT,
                            service=pod_service,
                            summary=(
                                f"Pod '{pod_name}' ({cs.name}) hit {reason} "
                                f"(restarts={restarts}, exit_code={exit_code})."
                            ),
                            detail=" | ".join(detail_parts),
                            severity=sev,
                            anomalous=True,
                            raw={
                                "pod": pod_name,
                                "container": cs.name,
                                "namespace": namespace,
                                "reason": reason,
                                "exit_code": exit_code,
                                "restarts": restarts,
                            },
                            **self._source_time(getattr(last_term, "finished_at", None)),
                        )
                    )

        # Collect Kubernetes Warning events in the namespace
        try:
            events_resp = v1.list_namespaced_event(namespace=namespace, _request_timeout=request_timeout)
            warnings = [
                ev
                for ev in (getattr(events_resp, "items", []) or [])
                if getattr(ev, "type", None) == "Warning"
            ]
            if incident.service:
                svc = incident.service.lower()
                svc_warnings = [
                    ev for ev in warnings
                    if svc in str(getattr(getattr(ev, "involved_object", None), "name", "") or "").lower()
                    or svc in str(getattr(ev, "message", "") or "").lower()
                ]
                if svc_warnings:
                    warnings = svc_warnings
            for ev in warnings[:5]:
                obj_name = getattr(getattr(ev, "involved_object", None), "name", "unknown")
                reason = getattr(ev, "reason", "Warning")
                msg = getattr(ev, "message", "")
                count = getattr(ev, "count", 1) or 1
                evidence.append(
                    Evidence(
                        source=self.name,
                        kind=EvidenceKind.K8S_EVENT,
                        summary=f"K8s Warning [{reason}] on {obj_name}: {msg}",
                        detail=f"count={count}, namespace={namespace}",
                        severity=Severity.HIGH if reason in {"OOMKilling", "BackOff", "Unhealthy"} else Severity.MEDIUM,
                        anomalous=True,
                        raw={
                            "object": obj_name,
                            "reason": reason,
                            "message": msg,
                            "count": count,
                            "namespace": namespace,
                        },
                        **self._source_time(
                            getattr(ev, "last_timestamp", None) or getattr(ev, "event_time", None)
                        ),
                    )
                )
        except Exception:  # noqa: BLE001 - pod inspection still succeeds if events RBAC differs
            pass

        # Collect Kubernetes Deployment / ReplicaSet rollout history (AppsV1Api)
        try:
            apps_v1 = _make_api(client.AppsV1Api)
            deployments_resp = apps_v1.list_namespaced_deployment(namespace=namespace, _request_timeout=request_timeout)
            rs_resp = apps_v1.list_namespaced_replica_set(namespace=namespace, _request_timeout=request_timeout)
            deployments = list(getattr(deployments_resp, "items", []) or [])
            replica_sets = list(getattr(rs_resp, "items", []) or [])

            for dep in deployments:
                dep_meta = getattr(dep, "metadata", None)
                dep_name = getattr(dep_meta, "name", None) or "unknown"
                dep_ann = getattr(dep_meta, "annotations", None) or {}
                dep_labels = getattr(dep_meta, "labels", None) or {}
                dep_service = (
                    dep_labels.get("service")
                    or dep_labels.get("app")
                    or dep_name
                )
                revision = dep_ann.get("deployment.kubernetes.io/revision")
                change_cause = dep_ann.get("kubernetes.io/change-cause")

                # Find ReplicaSets owned by or matching this deployment, sorted newest first.
                matching_rs = [
                    rs
                    for rs in replica_sets
                    if (getattr(getattr(rs, "metadata", None), "name", "") or "").startswith(
                        f"{dep_name}-"
                    )
                ]
                matching_rs.sort(
                    key=lambda r: int(
                        (getattr(getattr(r, "metadata", None), "annotations", None) or {}).get(
                            "deployment.kubernetes.io/revision", "0"
                        )
                        or "0"
                    ),
                    reverse=True,
                )

                deployed_at = None
                images: list[str] = []
                config_changes: list[str] = []
                if matching_rs:
                    latest_rs = matching_rs[0]
                    rs_meta = getattr(latest_rs, "metadata", None)
                    rs_ts = getattr(rs_meta, "creation_timestamp", None)
                    if rs_ts is not None:
                        deployed_at = rs_ts.isoformat() if hasattr(rs_ts, "isoformat") else str(rs_ts)
                    if not revision:
                        revision = (getattr(rs_meta, "annotations", None) or {}).get(
                            "deployment.kubernetes.io/revision"
                        )
                    containers = (
                        getattr(
                            getattr(getattr(latest_rs, "spec", None), "template", None),
                            "spec",
                            None,
                        )
                    )
                    latest_containers = getattr(containers, "containers", None) or []
                    images = [getattr(c, "image", "") for c in latest_containers if getattr(c, "image", None)]

                    if len(matching_rs) > 1:
                        prev_spec = getattr(
                            getattr(getattr(matching_rs[1], "spec", None), "template", None),
                            "spec",
                            None,
                        )
                        prev_containers = getattr(prev_spec, "containers", None) or []
                        prev_images = [
                            getattr(c, "image", "")
                            for c in prev_containers
                            if getattr(c, "image", None)
                        ]
                        if prev_images and images and prev_images != images:
                            config_changes.append(
                                f"image updated: {', '.join(prev_images)} -> {', '.join(images)}"
                            )
                        # Compare container memory/cpu limits if present
                        for c_new, c_old in zip(latest_containers, prev_containers, strict=False):
                            new_lim = getattr(getattr(c_new, "resources", None), "limits", None)
                            old_lim = getattr(getattr(c_old, "resources", None), "limits", None)
                            if new_lim != old_lim:
                                config_changes.append(
                                    f"limits({getattr(c_new, 'name', 'app')}): {old_lim} -> {new_lim}"
                                )

                svc_matches = bool(
                    incident.service
                    and incident.service.lower() in str(dep_service).lower()
                )
                evidence.append(
                    Evidence(
                        source=self.name,
                        kind=EvidenceKind.DEPLOYMENT,
                        service=dep_service,
                        summary=(
                            f"K8s rollout Deployment/{dep_name} rev={revision or '?'} "
                            f"({', '.join(images) if images else 'image n/a'})"
                        ),
                        detail=(
                            "; ".join(
                                part
                                for part in [
                                    f"deployed_at={deployed_at}" if deployed_at else None,
                                    f"change_cause={change_cause}" if change_cause else None,
                                    *config_changes,
                                ]
                                if part
                            )
                            or None
                        ),
                        severity=Severity.HIGH if svc_matches else Severity.INFO,
                        anomalous=svc_matches,
                        raw={
                            "deployment_id": f"k8s:{namespace}/{dep_name}",
                            "deployment": dep_name,
                            "namespace": namespace,
                            "rollout_revision": str(revision) if revision is not None else None,
                            "deployed_at": deployed_at,
                            "change_cause": change_cause,
                            "images": images,
                            "config_changes": config_changes,
                            "affected_services": [dep_service],
                            "rollout_history_count": len(matching_rs),
                        },
                        **self._source_time(deployed_at),
                    )
                )
        except Exception:  # noqa: BLE001 - rollout history optional if AppsV1Api unavailable
            pass

        summary_anomalous = crashloop > 0 or oom_killed > 0
        evidence.insert(
            0,
            Evidence(
                source=self.name,
                kind=EvidenceKind.K8S_EVENT,
                summary=(
                    f"{running}/{len(pods)} pods Running, {crashloop} CrashLoopBackOff, "
                    f"{oom_killed} OOMKilled (restarts={total_restarts}) in namespace '{namespace}'."
                ),
                severity=Severity.HIGH if summary_anomalous else Severity.INFO,
                anomalous=summary_anomalous,
                raw={
                    "namespace": namespace,
                    "pod_count": len(pods),
                    "running": running,
                    "crashloop": crashloop,
                    "oom_killed": oom_killed,
                    "restarts": total_restarts,
                    "k8s_services": sorted(k8s_service_names),
                    "dependency_edges": k8s_edges,
                },
            ),
        )
        return evidence
