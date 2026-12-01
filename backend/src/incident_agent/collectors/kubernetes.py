"""Kubernetes events / pod status collector."""

from __future__ import annotations

import os

from ..models import Evidence, EvidenceKind, Incident, Severity
from .base import Collector

#: Path present inside a pod when running with an in-cluster service account.
_INCLUSTER_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"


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

        if self.settings.kubeconfig:
            config.load_kube_config(config_file=self.settings.kubeconfig)
        else:
            config.load_incluster_config()
        v1 = client.CoreV1Api()
        namespace = incident.namespace or self.settings.k8s_namespace
        pods_resp = v1.list_namespaced_pod(namespace=namespace)
        all_pods = list(getattr(pods_resp, "items", []) or [])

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
                        )
                    except Exception:  # noqa: BLE001
                        try:
                            log_tail = v1.read_namespaced_pod_log(
                                name=pod_name,
                                namespace=namespace,
                                container=cs.name,
                                tail_lines=15,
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
                        )
                    )

        # Collect Kubernetes Warning events in the namespace
        try:
            events_resp = v1.list_namespaced_event(namespace=namespace)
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
                    )
                )
        except Exception:  # noqa: BLE001 - pod inspection still succeeds if events RBAC differs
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
                },
            ),
        )
        return evidence
