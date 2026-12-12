"""按任务签发凭证：限 scope、限有效期、限任务。

三个约束都必须在调用前校验，而不是"信任 agent 会自己守规矩"：
- scope：这个 agent 到底能碰什么
- 有效期：凭证泄漏后的暴露窗口
- task_id：任务 A 的凭证不能被任务 B 复用
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field

from .errors import OrchestrationError


class CredentialError(OrchestrationError):
    code = "CREDENTIAL_DENIED"


@dataclass(frozen=True)
class Credential:
    token: str
    task_id: str
    role: str
    scopes: frozenset[str]
    issued_at: float
    expires_at: float
    revoked: bool = False

    def is_expired(self, now: float | None = None) -> bool:
        return (now or time.time()) >= self.expires_at

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


class CredentialBroker:
    """最小实现：签发票据 + 校验。生产应换成 STS / Vault 短期凭证。"""

    def __init__(self, default_ttl_s: float = 3_600.0, *, clock=time.time) -> None:
        self.default_ttl_s = default_ttl_s
        self._clock = clock
        self._issued: dict[str, Credential] = {}

    def issue(
        self,
        *,
        task_id: str,
        role: str,
        scopes: set[str] | frozenset[str],
        ttl_s: float | None = None,
    ) -> Credential:
        now = self._clock()
        cred = Credential(
            token=secrets.token_urlsafe(24),
            task_id=task_id,
            role=role,
            scopes=frozenset(scopes),
            issued_at=now,
            expires_at=now + (ttl_s if ttl_s is not None else self.default_ttl_s),
        )
        self._issued[cred.token] = cred
        return cred

    def revoke(self, token: str) -> None:
        cred = self._issued.get(token)
        if cred is not None:
            self._issued[token] = Credential(
                token=cred.token,
                task_id=cred.task_id,
                role=cred.role,
                scopes=cred.scopes,
                issued_at=cred.issued_at,
                expires_at=cred.expires_at,
                revoked=True,
            )

    def require(self, cred: Credential | None, *, scope: str, task_id: str) -> Credential:
        """校验不通过一律抛 CredentialError（不可重试）。"""
        if cred is None:
            raise CredentialError("缺少凭证", code="NO_CREDENTIAL")
        stored = self._issued.get(cred.token)
        if stored is None or stored.revoked:
            raise CredentialError("凭证已撤销或不存在", code="CREDENTIAL_REVOKED")
        if stored.is_expired(self._clock()):
            raise CredentialError("凭证已过期", code="CREDENTIAL_EXPIRED")
        if stored.task_id != task_id:
            raise CredentialError(
                f"凭证不能跨任务使用: {stored.task_id} != {task_id}", code="CREDENTIAL_TASK_MISMATCH"
            )
        if not stored.has_scope(scope):
            raise CredentialError(f"scope 不足: 需要 {scope}", code="SCOPE_DENIED")
        return stored