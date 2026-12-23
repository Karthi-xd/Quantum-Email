"""Q-Mail server.

It never sees plaintext or private keys: browsers generate the ML-KEM /
ML-DSA keys, encrypt, sign, verify and decrypt.  The server stores public keys,
ciphertext and encrypted metadata documents on IPFS; CIDs are verified on
every read.  There is no SQL database in the runtime path.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from dilithium_py.ml_dsa import ML_DSA_65
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from . import backup, ipfs, pow, proxy, registry
from .config import Settings, load_settings
from .ipfs import IPFSError
from .limits import RateLimiter
from .store import IPFSStore

NAME = r"^[a-z0-9][a-z0-9._-]{0,31}$"
ADDRESS = r"^[a-z0-9][a-z0-9._-]{0,31}@[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?(?::\d{1,5})?$"
B64_KEY = Field(max_length=4096)
SERVER_CTX = b"qmail-server-challenge"
RECOVERY_CTX = b"qmail-recovery"
SERVER_LIST_CTX = b"qmail-server-list"
PREKEY_CTX = b"qmail-prekey"

now_iso = lambda: datetime.now(timezone.utc).isoformat()
b64 = lambda b: base64.b64encode(b).decode()


def unb64(s: str, size: int | None = None, max_size: int | None = None) -> bytes:
    try:
        raw = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "Invalid base64") from None
    if size is not None and len(raw) != size:
        raise HTTPException(400, "Unexpected field size")
    if max_size is not None and len(raw) > max_size:
        raise HTTPException(413, "Field too large")
    return raw


class Envelope(BaseModel):
    kem_ct: str = Field(max_length=1500)          # 1088 bytes
    nonce: str = Field(max_length=16)             # 12 bytes
    body_ct: str = Field(max_length=250_000)
    chunks: list[str] = Field(default_factory=list, max_length=256)
    blobs: list[str] = Field(default_factory=list, max_length=256)
    prekey: str | None = Field(default=None, max_length=64)


class PowIn(BaseModel):
    nonce: str = Field(max_length=64)
    expires: int


class RegisterIn(BaseModel):
    name: str = Field(pattern=NAME)
    salt: str = Field(max_length=24)
    auth: str = Field(max_length=44)
    kem_pub: str = B64_KEY
    dsa_pub: str = B64_KEY
    vault: str = Field(max_length=40_000)
    recovery_vault: str = Field(max_length=40_000)
    key_bundle: str | None = Field(default=None, max_length=20_000)


class LoginIn(BaseModel):
    name: str = Field(pattern=NAME)
    auth: str = Field(max_length=44)


class PasswordIn(BaseModel):
    auth: str = Field(max_length=44)
    new_auth: str = Field(max_length=44)
    salt: str = Field(max_length=24)
    vault: str = Field(max_length=40_000)


class RecoveryStartIn(BaseModel):
    name: str = Field(pattern=NAME)


class RecoveryFinishIn(BaseModel):
    name: str = Field(pattern=NAME)
    challenge_id: str = Field(max_length=128)
    signature: str = Field(max_length=6000)
    new_auth: str = Field(max_length=44)
    salt: str = Field(max_length=24)
    vault: str = Field(max_length=40_000)
    recovery_vault: str | None = Field(default=None, max_length=40_000)


class DeliverIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    to: str = Field(pattern=NAME)
    sender: str = Field(alias="from", pattern=ADDRESS)
    envelope: Envelope
    pow: PowIn
    signature: str | None = Field(default=None, max_length=6000)


class SentIn(BaseModel):
    envelope: Envelope
    recipients: list[str] = Field(default_factory=list, max_length=64)


class BlobIn(BaseModel):
    data: str = Field(max_length=300_000)
    pow: PowIn | None = None
    ticket: str | None = Field(default=None, max_length=4096)


class ServerListIn(BaseModel):
    raw: str = Field(max_length=100_000)


class PrekeyIn(BaseModel):
    key_id: str = Field(max_length=64)
    kem_pub: str = Field(max_length=2000)
    signature: str = Field(max_length=6000)
    expires: int


class BlockIn(BaseModel):
    sender: str = Field(pattern=ADDRESS)


class AcceptIn(BaseModel):
    sender: str | None = Field(default=None, pattern=ADDRESS)


class RegistryProofIn(BaseModel):
    owner: str = Field(max_length=64)
    key_cid: str = Field(max_length=128)
    server_list_cid: str = Field(max_length=128)


class SyncOp(BaseModel):
    cid: str = Field(max_length=128)
    folder: str | None = None
    is_read: bool | None = None
    deleted: bool | None = None
    updated_at: float


class SyncIn(BaseModel):
    ops: list[SyncOp] = Field(max_length=500)


class RearchiveIn(BaseModel):
    envelope: Envelope


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    settings.validate()
    store = IPFSStore(settings)
    ipfs.configure(settings)
    limiter = RateLimiter(settings.redis_url)

    async def cleanup_old_blobs(now: float | None = None) -> int:
        """Unpin and forget old unreferenced uploads (periodic GC)."""
        now = time.time() if now is None else now
        cutoff = datetime.fromtimestamp(now - settings.blob_ttl, tz=timezone.utc).isoformat()
        return await store.cleanup_old_blobs(cutoff)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await store.ensure_ready()
        stop = asyncio.Event()

        async def gc_loop():
            while not stop.is_set():
                try:
                    await cleanup_old_blobs()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(stop.wait(), timeout=max(0.05, settings.blob_gc_interval))
                except asyncio.TimeoutError:
                    pass

        task = asyncio.create_task(gc_loop()) if settings.blob_gc_interval > 0 else None
        try:
            yield
        finally:
            stop.set()
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            await store.close()
            await limiter.close()

    app = FastAPI(title="Q-Mail server", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    app.state.cleanup_blobs = cleanup_old_blobs
    app.state.store = store

    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["Authorization", "Content-Type"])

    @app.middleware("http")
    async def guard(request: Request, call_next):
        await store.ensure_ready()
        length = request.headers.get("content-length")
        if request.method == "POST" and (length is None or not length.isdigit() or int(length) > 500_000):
            return JSONResponse({"detail": "Request too large"}, status_code=413,
                                headers={"Access-Control-Allow-Origin": "*"})
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; img-src 'self' data: blob:; "
            "connect-src 'self' https: http://localhost:* http://127.0.0.1:*; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        return response

    @app.exception_handler(RequestValidationError)
    def invalid(_: Request, exc: RequestValidationError):
        msg = "; ".join(f"{e['loc'][-1]}: {e['msg']}" for e in exc.errors())
        return JSONResponse({"detail": msg}, status_code=422)

    async def throttle(request: Request, what: str, limit: int, window: int, who: str | None = None):
        who = who or (request.client.host if request.client else "unknown")
        if not await limiter.allow(f"{what}:{who}", limit, window):
            raise HTTPException(429, "Too many requests - wait a few minutes")

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def uploader_key(ip: str) -> str:
        return hmac.new(settings.server_secret.encode(), f"upload-ip:{ip}".encode(),
                        hashlib.sha256).hexdigest()[:32]

    def issue_upload_ticket(name: str, ip: str) -> str:
        exp = int(time.time()) + settings.upload_ticket_ttl
        payload = json.dumps({"sub": name, "ip": ip, "exp": exp},
                             sort_keys=True, separators=(",", ":")).encode()
        body = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        sig = hmac.new(settings.server_secret.encode(),
                       b"qmail-upload-ticket\n" + body.encode(), hashlib.sha256).digest()
        return body + "." + base64.urlsafe_b64encode(sig).decode().rstrip("=")

    def verify_upload_ticket(ticket: str, ip: str) -> str | None:
        try:
            body, sig_part = ticket.split(".", 1)
            payload = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
            sig = base64.urlsafe_b64decode(sig_part + "=" * (-len(sig_part) % 4))
            want = hmac.new(settings.server_secret.encode(),
                            b"qmail-upload-ticket\n" + body.encode(), hashlib.sha256).digest()
            if not hmac.compare_digest(sig, want):
                return None
            data = json.loads(payload)
            if int(data["exp"]) <= time.time() or data.get("ip") != ip:
                return None
            return str(data["sub"])
        except Exception:
            return None

    sender_key_cache: dict[str, tuple[float, bytes]] = {}

    async def sender_dsa_key(sender: str) -> bytes | None:
        user_part, host = sender.split("@", 1)
        if host == settings.domain.lower():
            u = await store.get_user(user_part)
            return bytes(u["dsa_pub"]) if (u and u["dsa_pub"]) else None
        now = time.time()
        cached = sender_key_cache.get(sender)
        if cached and cached[0] > now:
            return cached[1]
        host_name = host.split(":")[0]
        scheme = "http" if (settings.proxy_allow_private and
                            host_name in ("localhost", "127.0.0.1", "::1")) else "https"
        try:
            raw_resp = await proxy.safe_get(
                f"{scheme}://{host}/api/users/{user_part}", settings.proxy_max_bytes,
                timeout=5.0, allow_private=settings.proxy_allow_private)
            data = json.loads(raw_resp)
            raw = base64.b64decode(data["raw"], validate=True)
            cid = str(data["cid"])
            if not ipfs.verify_cid(cid, raw):
                return None
            keys = ipfs.parse_key_bundle(raw)
            if base64.b64encode(keys.dilithium).decode() != data.get("dsa_pub"):
                return None
        except Exception:
            return None
        if len(sender_key_cache) > 1024:
            sender_key_cache.clear()
        sender_key_cache[sender] = (now + 300, keys.dilithium)
        return keys.dilithium

    async def verify_sender_proof(sender: str, to: str, env_dict: dict, expires: int,
                                  signature: str | None) -> bool:
        if not signature:
            return False
        try:
            sig = base64.b64decode(signature, validate=True)
            if len(sig) != 3309:
                return False
            dsa = await sender_dsa_key(sender)
            if not dsa:
                return False
            msg = pow.delivery_message(to, sender, env_dict, expires)
            return bool(ML_DSA_65.verify(dsa, msg, sig, ctx=pow.DELIVERY_CTX))
        except Exception:
            return False

    async def current(authorization: str | None = Header(None)) -> str:
        if authorization and authorization.startswith("Bearer "):
            name = await store.session_name(authorization[7:])
            if name:
                return name
        raise HTTPException(401, "Session expired - please log in again")

    async def optional_current(authorization: str | None = Header(None)) -> str | None:
        try:
            return await current(authorization)
        except HTTPException:
            return None

    async def get_user(name: str):
        return await store.get_user(name)

    def fake_salt(name: str) -> bytes:
        return hmac.new(settings.server_secret.encode(), name.encode(), hashlib.sha256).digest()[:16]

    async def fetch_raw_cid(cid: str) -> bytes:
        try:
            return await asyncio.to_thread(ipfs.fetch_blob_verified, cid)
        except IPFSError as e:
            raise HTTPException(502, f"Could not fetch content from IPFS: {e}")

    # ------------------------------------------------------------- info ------
    @app.get("/api/info")
    def info():
        return {
            "service": "qmail", "version": 3, "domain": settings.domain,
            "pow_difficulty": settings.pow_difficulty,
            "max_message_bytes": settings.max_message_bytes,
            "max_attachment_bytes": settings.max_attachment_bytes,
            "max_envelope_bytes": settings.max_envelope_bytes,
            "max_chunks": settings.max_chunks,
            "external_email": False,
        }

    # ---------------------------------------------------------- accounts -----
    @app.post("/api/register")
    async def register(body: RegisterIn, request: Request):
        # Generic, strictly rate-limited flow.  A taken name still returns 409:
        # registration inherently reveals whether a name is free.
        await throttle(request, "register", 10, 3600)
        salt, auth = unb64(body.salt, 16), unb64(body.auth, 32)
        vault = unb64(body.vault, max_size=30_000)
        recovery_vault = unb64(body.recovery_vault, max_size=30_000)
        if len(vault) < 28 or len(recovery_vault) < 28:
            raise HTTPException(400, "Invalid vault")
        kem = unb64(body.kem_pub, ipfs.KEM_PUB_LEN)
        dsa = unb64(body.dsa_pub, ipfs.DSA_PUB_LEN)
        if await get_user(body.name):
            raise HTTPException(409, "That name is taken on this server")
        if body.key_bundle:
            raw = unb64(body.key_bundle, max_size=ipfs.MAX_SINGLE_BLOCK)
            try:
                parsed = ipfs.parse_key_bundle(raw)
            except IPFSError as e:
                raise HTTPException(400, str(e))
            if parsed.kyber != kem or parsed.dilithium != dsa:
                raise HTTPException(400, "Key bundle does not match public keys")
            try:
                cid = await asyncio.to_thread(ipfs.upload_key_bundle, raw)
            except IPFSError as e:
                raise HTTPException(502, f"Could not publish keys to IPFS: {e}")
        else:
            try:
                cid = await asyncio.to_thread(ipfs.upload_keys_to_ipfs, kem, dsa)
            except IPFSError as e:
                raise HTTPException(502, f"Could not publish keys to IPFS: {e}")
        try:
            token = await store.create_user(
                body.name, salt=salt, auth=auth,
                key_cid=cid, vault=vault, recovery_vault=recovery_vault,
                dsa_pub=dsa, kem_pub=kem)
            return {"token": token, "cid": cid}
        except HTTPException:
            # Only discard a newly published bundle; never unpin a CID that an
            # existing account might still reference (identical keys => same CID).
            await store.unpin_if_unreferenced(cid)
            raise
        except IPFSError as e:
            await store.unpin_if_unreferenced(cid)
            raise HTTPException(502, f"Could not publish account to IPFS: {e}")

    @app.get("/api/salt/{name}")
    async def salt(name: str, request: Request):
        await throttle(request, "salt", 60, 900)
        # Stable fake salt for unknown names: equal response and timing classes,
        # so /api/salt no longer reveals which accounts exist.
        u = await get_user(name)
        return {"salt": b64(u["salt"] if u else fake_salt(name))}

    @app.post("/api/login")
    async def login(body: LoginIn, request: Request):
        await throttle(request, "login", 30, 900)
        await throttle(request, "login-name", 10, 900,
                       f"{body.name}|{request.client.host if request.client else ''}")
        try:
            auth = unb64(body.auth, 32)
        except HTTPException:
            auth = None
        u = await store.authenticate(body.name, auth)
        if not u:
            raise HTTPException(401, "Invalid address or password")
        token = await store.new_session(body.name)
        raw = await fetch_raw_cid(u["key_cid"])
        return {
            "token": token, "vault": b64(u["vault"]), "key_cid": u["key_cid"],
            "key_bundle": b64(raw),
            "recovery_vault": b64(u["recovery_vault"]) if u["recovery_vault"] else None,
            "kem_pub": b64(u["kem_pub"]), "dsa_pub": b64(u["dsa_pub"]),
            "server_list_cid": u["server_list_cid"],
        }

    @app.post("/api/password")
    async def password(body: PasswordIn, request: Request, name: str = Depends(current)):
        await throttle(request, "password", 5, 900, name)
        salt = unb64(body.salt, 16)
        new_auth = unb64(body.new_auth, 32)
        vault = unb64(body.vault, max_size=30_000)
        try:
            old_auth = unb64(body.auth, 32)
        except HTTPException:
            old_auth = None
        if not await store.authenticate(name, old_auth):
            raise HTTPException(400, "Current password is incorrect")
        try:
            token = await store.change_password(
                name, new_auth=new_auth, salt=salt, vault=vault)
        except IPFSError as e:
            raise HTTPException(502, f"Could not update account on IPFS: {e}")
        return {"token": token}

    @app.post("/api/logout")
    async def logout(authorization: str | None = Header(None), _: str = Depends(current)):
        if authorization and authorization.startswith("Bearer "):
            await store.revoke_session(authorization[7:])
        return {"ok": True}

    # ---------------------------------------------------------- recovery -----
    @app.post("/api/recovery/start")
    async def recovery_start(body: RecoveryStartIn, request: Request):
        await throttle(request, "recovery-start", 10, 900)
        pub, priv = await store.server_keys()
        challenge = secrets.token_bytes(32)
        sig = ML_DSA_65.sign(priv, challenge, ctx=SERVER_CTX)
        cid = secrets.token_urlsafe(24)
        expires = time.time() + 300
        u = await get_user(body.name)
        recovery_vault = b64(u["recovery_vault"]) if (u and u["recovery_vault"]) else b64(os.urandom(256))
        if u:
            await store.put_recovery_challenge(cid, body.name, challenge, sig, expires)
        return {
            "challenge_id": cid, "challenge": b64(challenge), "expires": expires,
            "server_sig": b64(sig), "server_pub": b64(pub),
            "recovery_vault": recovery_vault,
            "kem_pub": b64(u["kem_pub"]) if (u and u["kem_pub"]) else None,
            "dsa_pub": b64(u["dsa_pub"]) if (u and u["dsa_pub"]) else None,
        }

    @app.post("/api/recovery/finish")
    async def recovery_finish(body: RecoveryFinishIn, request: Request):
        await throttle(request, "recovery-finish", 10, 900)
        sig = unb64(body.signature, 3309)
        new_auth = unb64(body.new_auth, 32)
        salt = unb64(body.salt, 16)
        vault = unb64(body.vault, max_size=30_000)
        ch = await store.get_recovery_challenge(body.challenge_id)
        u = await get_user(body.name)
        if not ch or not u or ch["name"] != body.name or ch["used"] or ch["expires"] < time.time():
            raise HTTPException(400, "Recovery challenge invalid or expired")
        if not u["dsa_pub"] or not ML_DSA_65.verify(u["dsa_pub"], ch["challenge"], sig, ctx=RECOVERY_CTX):
            raise HTTPException(400, "Recovery signature is invalid")
        rv: bytes | None = None
        if body.recovery_vault:
            candidate = unb64(body.recovery_vault, max_size=30_000)
            if len(candidate) >= 28:
                rv = candidate
        try:
            token = await store.finish_recovery(
                body.name, new_auth=new_auth,
                salt=salt, vault=vault, recovery_vault=rv,
                challenge_id=body.challenge_id)
        except HTTPException:
            raise
        except IPFSError as e:
            raise HTTPException(502, f"Could not update account on IPFS: {e}")
        return {"token": token}

    # ------------------------------------------------------------- lookup ----
    @app.get("/api/users/{name}")
    async def lookup(name: str, request: Request):
        # Account names are enumerable because senders need real public keys;
        # strict per-IP limits make bulk discovery impractical.
        await throttle(request, "lookup", settings.lookup_limit, settings.lookup_window)
        u = await get_user(name)
        if not u:
            raise HTTPException(404, "No such account on this server")
        raw = await fetch_raw_cid(u["key_cid"])
        return {
            "kem_pub": b64(u["kem_pub"]), "dsa_pub": b64(u["dsa_pub"]),
            "cid": u["key_cid"], "raw": b64(raw),
            "server_list_cid": u["server_list_cid"],
        }

    @app.post("/api/proxy/keys")
    async def proxy_keys(body: dict, request: Request, name: str = Depends(current)):
        await throttle(request, "proxy", 300, 900, name)
        address = str(body.get("address", "")).strip().lower()
        if not re.fullmatch(ADDRESS, address):
            raise HTTPException(400, "Invalid address")
        user_part, host = address.split("@", 1)
        host_name = host.split(":")[0]
        scheme = "http" if (settings.proxy_allow_private and host_name in ("localhost", "127.0.0.1", "::1")) else "https"
        url = f"{scheme}://{host}/api/users/{user_part}"
        try:
            raw_resp = await proxy.safe_get(url, settings.proxy_max_bytes, timeout=8.0,
                                            allow_private=settings.proxy_allow_private)
        except proxy.FetchError as e:
            raise HTTPException(502, f"Could not fetch remote keys: {e}")
        try:
            data = json.loads(raw_resp)
            if not isinstance(data, dict) or not {"kem_pub", "dsa_pub", "cid"}.issubset(data):
                raise ValueError
        except Exception:
            raise HTTPException(502, "Remote server returned invalid key data")
        return data

    def _proxy_target(body: dict) -> tuple[str, str, str]:
        address = str(body.get("address", "")).strip().lower()
        if not re.fullmatch(ADDRESS, address):
            raise HTTPException(400, "Invalid address")
        user_part, host = address.split("@", 1)
        host_name = host.split(":")[0]
        scheme = "http" if (settings.proxy_allow_private and host_name in ("localhost", "127.0.0.1", "::1")) else "https"
        return user_part, host, scheme

    async def _proxy_fetch(url: str, max_bytes: int, label: str) -> dict:
        try:
            raw_resp = await proxy.safe_get(url, max_bytes, timeout=8.0,
                                            allow_private=settings.proxy_allow_private)
        except proxy.FetchError as e:
            raise HTTPException(502, f"Could not fetch remote {label}: {e}")
        try:
            data = json.loads(raw_resp)
            if not isinstance(data, dict):
                raise ValueError
        except Exception:
            raise HTTPException(502, f"Remote server returned invalid {label} data")
        return data

    @app.post("/api/proxy/prekeys")
    async def proxy_prekeys(body: dict, request: Request, name: str = Depends(current)):
        await throttle(request, "proxy", 300, 900, name)
        user_part, host, scheme = _proxy_target(body)
        data = await _proxy_fetch(f"{scheme}://{host}/api/prekeys/{user_part}",
                                  max(settings.proxy_max_bytes, 262_144), "prekeys")
        if not isinstance(data.get("items"), list):
            raise HTTPException(502, "Remote server returned invalid prekey data")
        return data

    @app.post("/api/proxy/server-list")
    async def proxy_server_list(body: dict, request: Request, name: str = Depends(current)):
        await throttle(request, "proxy", 300, 900, name)
        user_part, host, scheme = _proxy_target(body)
        data = await _proxy_fetch(f"{scheme}://{host}/api/server-list/{user_part}",
                                  settings.proxy_max_bytes, "server list")
        if not {"cid", "raw"}.issubset(data):
            raise HTTPException(502, "Remote server returned invalid server list data")
        return data

    # --------------------------------------------------------------- mail ----
    def validate_envelope(env: Envelope) -> dict:
        unb64(env.kem_ct, 1088)
        unb64(env.nonce, 12)
        body = unb64(env.body_ct)
        if not body:
            raise HTTPException(400, "Empty message")
        if len(env.chunks) + len(env.blobs) > settings.max_chunks:
            raise HTTPException(413, f"Too many chunks (max {settings.max_chunks})")
        for cid in [*env.chunks, *env.blobs]:
            if not ipfs.is_valid_cid(cid):
                raise HTTPException(400, "Invalid chunk CID")
        d = env.model_dump()
        if not d.get("chunks"):
            d.pop("chunks", None)
        if not d.get("blobs"):
            d.pop("blobs", None)
        if not d.get("prekey"):
            d.pop("prekey", None)
        raw = pow.canonical_envelope(d)
        if len(raw) > settings.max_envelope_bytes:
            raise HTTPException(413, f"Envelope too large (max {settings.max_envelope_bytes} bytes); use chunking")
        return d

    async def store_mail(owner: str, folder: str, env: Envelope,
                         add_contacts: list[str] | None = None) -> int:
        d = validate_envelope(env)
        data = pow.canonical_envelope(d)
        chunks = list(dict.fromkeys([*(d.get("chunks") or []), *(d.get("blobs") or [])]))
        quota = {"inbox": settings.mailbox_quota, "requests": settings.requests_quota,
                 "sent": settings.sent_quota}[folder]
        try:
            return await store.add_mail(owner, folder, data, chunks, quota,
                                        add_contacts=add_contacts)
        except IPFSError as e:
            raise HTTPException(502, f"Could not publish message metadata to IPFS: {e}")

    @app.post("/api/blobs/ticket")
    async def blob_ticket(request: Request, name: str = Depends(current)):
        await throttle(request, "blob-ticket", 60, 3600, name)
        return {
            "ticket": issue_upload_ticket(name, client_ip(request)),
            "expires": int(time.time()) + settings.upload_ticket_ttl,
        }

    @app.post("/api/blobs")
    async def upload_blob(body: BlobIn, request: Request, owner: str | None = Depends(optional_current)):
        ip = client_ip(request)
        await throttle(request, "blobs", 300, 3600)
        data = unb64(body.data, max_size=settings.max_blob_bytes)
        if len(data) > ipfs.MAX_SINGLE_BLOCK - 1024:
            raise HTTPException(413, "Chunk too large")
        if not data:
            raise HTTPException(400, "Empty chunk")

        use_pow = False
        pow_digest: str | None = None
        if body.ticket:
            ticket_owner = verify_upload_ticket(body.ticket, ip)
            if ticket_owner is None:
                raise HTTPException(401, "Invalid or expired upload ticket")
            if owner and owner != ticket_owner:
                raise HTTPException(403, "Upload ticket belongs to another account")
            owner = owner or ticket_owner
        elif body.pow:
            if not pow.check_expiry(body.pow.expires, settings.pow_ttl):
                raise HTTPException(400, "Proof-of-work expired")
            if not pow.valid_upload_solution(data, body.pow.expires, body.pow.nonce,
                                             settings.pow_difficulty):
                raise HTTPException(400, "Invalid proof-of-work")
            pow_digest = pow.upload_solution_digest(data, body.pow.expires, body.pow.nonce)
            use_pow = True
        else:
            raise HTTPException(401, "Proof-of-work or upload ticket required")

        cid = ipfs.compute_cid_v0(data)
        now = time.time()
        cutoff = datetime.fromtimestamp(now - settings.upload_ip_window,
                                        tz=timezone.utc).isoformat()
        uk = uploader_key(ip)
        try:
            existing = await store.check_blob_upload(
                cid, len(data), owner, uk, cutoff, settings.max_total_blob_bytes,
                settings.max_upload_bytes_per_ip, use_pow, pow_digest,
                body.pow.expires if body.pow else 0.0)
        except IPFSError as e:
            raise HTTPException(502, f"Could not read upload metadata from IPFS: {e}")
        if existing:
            return {"cid": cid}
        try:
            await asyncio.to_thread(ipfs.upload_blob, data)
        except IPFSError as e:
            raise HTTPException(502, f"Could not publish chunk: {e}")
        try:
            await store.record_blob(cid, len(data), owner, uk, now_iso())
        except IPFSError as e:
            raise HTTPException(502, f"Could not record upload metadata on IPFS: {e}")
        return {"cid": cid}

    @app.get("/api/ipfs/{cid}")
    async def get_ipfs(cid: str, request: Request, name: str = Depends(current)):
        await throttle(request, "ipfs-get", 600, 900, name)
        raw = await fetch_raw_cid(cid)
        return {"cid": cid, "raw": b64(raw)}

    @app.get("/api/blobs/{cid}")
    async def get_blob(cid: str, request: Request, name: str = Depends(current)):
        await throttle(request, "blob-get", 600, 900, name)
        raw = await fetch_raw_cid(cid)
        return {"cid": cid, "raw": b64(raw)}

    @app.delete("/api/blobs/{cid}")
    async def delete_blob(cid: str, name: str = Depends(current)):
        try:
            await store.delete_blob(cid, name)
        except IPFSError as e:
            raise HTTPException(502, f"Could not delete blob metadata on IPFS: {e}")
        return {"ok": True}

    @app.post("/api/deliver")
    async def deliver(body: DeliverIn, request: Request):
        """Open to anyone, like inbound email.

        Proof-of-work is checked before any per-sender accounting so forged
        `from` values cannot rate-limit a real sender.  Only a sender whose
        ML-DSA signature verifies against their published key is "proven" and
        subject to per-sender limits, block lists and the known-contact Inbox
        rule.  Unproven senders always land in Requests and are limited by IP.
        """
        env_dict = body.envelope.model_dump()
        if not env_dict.get("chunks"):
            env_dict.pop("chunks", None)
        if not env_dict.get("blobs"):
            env_dict.pop("blobs", None)
        if not env_dict.get("prekey"):
            env_dict.pop("prekey", None)
        validate_envelope(body.envelope)
        if not pow.check_expiry(body.pow.expires, settings.pow_ttl):
            raise HTTPException(400, "Proof-of-work expired")
        if not pow.valid_solution(body.to, env_dict, body.pow.expires, body.pow.nonce,
                                  settings.pow_difficulty):
            raise HTTPException(400, "Invalid proof-of-work")
        digest = pow.solution_digest(body.to, env_dict, body.pow.expires, body.pow.nonce)

        await throttle(request, "deliver-ip", settings.deliver_ip_limit,
                       settings.deliver_ip_window)
        sender = body.sender.strip().lower()
        u = await get_user(body.to)
        if not u:
            await throttle(request, "deliver-lookup", settings.lookup_limit,
                           settings.lookup_window)
            raise HTTPException(404, "No such account on this server")
        proven = await verify_sender_proof(sender, body.to, env_dict,
                                           body.pow.expires, body.signature)
        if proven:
            await throttle(request, "deliver-sender", settings.deliver_sender_limit,
                           settings.deliver_sender_window, sender)
        await throttle(request, "deliver-to", settings.deliver_to_limit,
                       settings.deliver_to_window, body.to)
        try:
            known = await store.deliver_precheck(
                body.to, digest, body.pow.expires, proven, sender)
        except IPFSError as e:
            raise HTTPException(502, f"Could not read delivery metadata from IPFS: {e}")
        folder = "inbox" if (proven and known) else "requests"
        await store_mail(body.to, folder, body.envelope)
        return {"ok": True, "folder": folder}

    @app.post("/api/sent")
    async def sent(body: SentIn, request: Request, name: str = Depends(current)):
        await throttle(request, "sent", 120, 3600, name)
        await throttle(request, "sent-burst", 15, 60, name)
        recipients = []
        for addr in body.recipients:
            a = addr.strip().lower()
            if not re.fullmatch(ADDRESS, a):
                raise HTTPException(400, "Invalid recipient address")
            recipients.append(a)
        await store_mail(name, "sent", body.envelope, add_contacts=recipients or None)
        return {"ok": True}

    @app.get("/api/mail")
    async def mail(name: str = Depends(current),
                   folder: str | None = Query(default=None),
                   limit: int = Query(default=50, ge=1, le=100),
                   before: int | None = Query(default=None)):
        if folder and folder not in ("inbox", "requests", "sent"):
            raise HTTPException(400, "Unknown folder")
        items, next_cursor = await store.list_mail(name, folder, before, limit)
        return {"items": items, "nextCursor": next_cursor}

    @app.get("/api/mail/{mail_id}")
    async def message(mail_id: int, name: str = Depends(current)):
        row = await store.get_mail_row(name, mail_id)
        raw = await fetch_raw_cid(row["cid"])
        return {"cid": row["cid"], "raw": b64(raw),
                "envelope": json.loads(raw)}

    @app.post("/api/mail/{mail_id}/read")
    async def read(mail_id: int, name: str = Depends(current)):
        await store.mark_read(name, mail_id)
        return {"ok": True}

    @app.post("/api/mail/{mail_id}/accept")
    async def accept(mail_id: int, body: AcceptIn | None = None, name: str = Depends(current)):
        await store.accept_mail(name, mail_id, body.sender if body else None)
        return {"ok": True}

    @app.delete("/api/mail/{mail_id}")
    async def delete_mail(mail_id: int, name: str = Depends(current)):
        await store.delete_mail(name, mail_id)
        return {"ok": True}

    @app.post("/api/mail/{mail_id}/rearchive")
    async def rearchive(mail_id: int, body: RearchiveIn, name: str = Depends(current)):
        """Replace a stored envelope with one re-encrypted to the archive key."""
        d = validate_envelope(body.envelope)
        data = pow.canonical_envelope(d)
        new_chunks = list(dict.fromkeys([*(d.get("chunks") or []), *(d.get("blobs") or [])]))
        await store.get_mail_row(name, mail_id)
        try:
            new_cid = await asyncio.to_thread(ipfs.upload_blob, data)
        except IPFSError as e:
            raise HTTPException(502, f"Could not publish archive copy: {e}")
        try:
            await store.rearchive_mail(name, mail_id, new_cid, len(data), new_chunks)
        except Exception:
            await store.unpin_if_unreferenced(new_cid)
            raise
        return {"ok": True, "cid": new_cid}

    @app.get("/api/sync")
    async def sync_pull(name: str = Depends(current)):
        return {"items": await store.sync_rows(name)}

    @app.post("/api/sync")
    async def sync_push(body: SyncIn, name: str = Depends(current)):
        ops = [op.model_dump() for op in body.ops]
        applied = await store.sync_push(name, ops)
        return {"applied": applied}

    # ------------------------------------------------------ block / contacts -
    @app.get("/api/blocks")
    async def get_blocks(name: str = Depends(current)):
        return {"items": await store.list_blocks(name)}

    @app.post("/api/blocks")
    async def add_block(body: BlockIn, name: str = Depends(current)):
        await store.add_block(name, body.sender.strip().lower())
        return {"ok": True}

    @app.delete("/api/blocks/{sender:path}")
    async def remove_block(sender: str, name: str = Depends(current)):
        await store.remove_block(name, sender.strip().lower())
        return {"ok": True}

    # --------------------------------------------------------- server list ---
    @app.post("/api/server-list")
    async def publish_server_list(body: ServerListIn, name: str = Depends(current)):
        raw = unb64(body.raw, max_size=100_000)
        try:
            doc = json.loads(raw)
            version = int(doc["version"])
            address = str(doc["address"])
            sig = base64.b64decode(doc["sig"], validate=True)
            servers = doc["servers"]
            if doc.get("v") != 1 or not isinstance(servers, list) or not servers:
                raise ValueError
            if not all(isinstance(s, str) and s.startswith(("https://", "http://localhost", "http://127.0.0.1"))
                       for s in servers):
                raise ValueError
            if address.split("@")[0] != name:
                raise ValueError
        except Exception:
            raise HTTPException(400, "Invalid server list")
        canonical = json.dumps({k: v for k, v in doc.items() if k != "sig"},
                               sort_keys=True, separators=(",", ":")).encode()
        u = await get_user(name)
        if not u or not u["dsa_pub"]:
            raise HTTPException(404, "No such account on this server")
        if not ML_DSA_65.verify(u["dsa_pub"], canonical, sig, ctx=SERVER_LIST_CTX):
            raise HTTPException(400, "Invalid server-list signature")
        if version <= int(u["server_list_version"] or 0):
            raise HTTPException(409, "Stale server-list version")
        try:
            cid = await asyncio.to_thread(ipfs.upload_blob, raw)
        except IPFSError as e:
            raise HTTPException(502, f"Could not publish server list: {e}")
        try:
            await store.set_server_list(name, cid, version)
        except Exception:
            await store.unpin_if_unreferenced(cid)
            raise
        return {"ok": True, "cid": cid, "version": version}

    @app.get("/api/server-list/{name}")
    async def get_server_list(name: str, request: Request):
        await throttle(request, "server-list", 300, 900)
        u = await get_user(name)
        if not u or not u["server_list_cid"]:
            raise HTTPException(404, "No server list published")
        raw = await fetch_raw_cid(u["server_list_cid"])
        return {"cid": u["server_list_cid"], "raw": b64(raw),
                "version": int(u["server_list_version"] or 0)}

    # ---------------------------------------------------- registry / prekeys -
    @app.post("/api/registry/proof")
    async def registry_proof(body: RegistryProofIn, name: str = Depends(current)):
        u = await get_user(name)
        if not u:
            raise HTTPException(404, "No such account")
        if body.key_cid != u["key_cid"]:
            raise HTTPException(400, "Key CID does not match your account")
        server_list_cid = body.server_list_cid or (u["server_list_cid"] or "")
        try:
            proof = registry.sign_authorization(
                settings, name, body.owner, body.key_cid, server_list_cid)
        except registry.RegistryError as e:
            raise HTTPException(503, str(e))
        return proof

    @app.post("/api/prekeys")
    async def publish_prekey(body: PrekeyIn, name: str = Depends(current)):
        kem = unb64(body.kem_pub, ipfs.KEM_PUB_LEN)
        sig = unb64(body.signature, 3309)
        if body.expires < time.time() - 5:
            raise HTTPException(400, "Prekey already expired")
        u = await get_user(name)
        address = f"{name}@{settings.domain}"
        msg = f"qmail-prekey-v1|{address}|{body.key_id}|{body.kem_pub}|{body.expires}".encode()
        if not u or not u["dsa_pub"] or not ML_DSA_65.verify(u["dsa_pub"], msg, sig, ctx=PREKEY_CTX):
            raise HTTPException(400, "Invalid prekey signature")
        await store.put_prekey(name, body.key_id, kem, sig, body.expires)
        return {"ok": True}

    @app.get("/api/prekeys/{name}")
    async def get_prekeys(name: str, request: Request):
        await throttle(request, "prekeys", 300, 900)
        rows = await store.get_prekeys(name)
        if not rows:
            raise HTTPException(404, "No active prekeys")
        return {"items": [{"key_id": p["key_id"], "kem_pub": p["kem_pub"],
                           "signature": p["signature"], "expires": p["expires"]}
                          for p in rows]}

    # ------------------------------------------------------------ backups ----
    @app.post("/api/admin/backup")
    async def admin_backup(request: Request, name: str = Depends(current)):
        raise HTTPException(404, "Backups run out-of-band with app.backup CLI")

    if os.path.isdir(settings.web_dir):
        app.mount("/", StaticFiles(directory=settings.web_dir, html=True), name="web")
    return app


def __getattr__(name: str):
    """Create the module-level ASGI app lazily so importing create_app never
    requires production secrets; `uvicorn app.main:app` still resolves it."""
    if name == "app":
        global app
        app = create_app()
        return app
    raise AttributeError(name)
