import asyncio
import json
import secrets
import threading
from base64 import b64decode, b64encode
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from kibernikto.storage.config import STORAGE_SETTINGS


class MCPToken(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    access_token: str = Field(pattern=r'^[a-zA-Z0-9._~+/-]+=*$', repr=False)
    refresh_token: str | None = Field(default=None, min_length=1, repr=False)
    expires_at: int | None = None
    scope: str
    issuer: str
    resource: str
    client_id: str


_RECORDS = TypeAdapter(dict[str, MCPToken])
_CONTEXT = b'kibernikto:mcp:v1:'
_WRITE_LOCK = threading.Lock()


class TokenStoreError(Exception):
    pass


class MCPTokenStore:
    """One authenticated envelope per Telegram user; one bot process per filestore."""

    def __init__(self, bot_token: str, root: Path | None = None) -> None:
        if not bot_token:
            raise ValueError('Missing bot token')
        self.directory = (root or Path(STORAGE_SETTINGS.FILESTORE_LOCATION).expanduser()) / 'chat_data' / 'mcp'
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_CONTEXT).derive(bot_token.encode())
        self._cipher = AESGCM(key)

    def _path(self, user_id: int) -> Path:
        if type(user_id) is not int or user_id <= 0:
            raise ValueError('Expected a Telegram user ID')
        return self.directory / f'{user_id}.json'

    def _read(self, path: Path) -> dict[str, MCPToken]:
        try:
            envelope = json.loads(path.read_bytes())
            raw = b64decode(envelope['v1'], validate=True)
            plaintext = self._cipher.decrypt(raw[:12], raw[12:], _CONTEXT + path.stem.encode())
            return _RECORDS.validate_json(plaintext)
        except FileNotFoundError:
            return {}
        except InvalidTag, ValueError, TypeError, KeyError:
            raise TokenStoreError('Invalid MCP file or bot key') from None

    def _save(self, path: Path, provider: str, token: MCPToken) -> None:
        with _WRITE_LOCK:
            records = self._read(path)
            records[provider] = token
            nonce = secrets.token_bytes(12)
            ciphertext = self._cipher.encrypt(nonce, _RECORDS.dump_json(records), _CONTEXT + path.stem.encode())
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            with NamedTemporaryFile('w', dir=self.directory, delete_on_close=False) as tmp:
                json.dump({'v1': b64encode(nonce + ciphertext).decode('ascii')}, tmp)
                tmp.close()
                Path(tmp.name).replace(path)

    async def save(self, user_id: int, provider: str, token: MCPToken) -> None:
        await asyncio.to_thread(self._save, self._path(user_id), provider, token)

    async def load(self, user_id: int, provider: str) -> MCPToken | None:
        records = await asyncio.to_thread(self._read, self._path(user_id))
        return records.get(provider)
