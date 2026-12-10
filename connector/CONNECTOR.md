# WeChat ClawBot (iLink Bot)

- `custom.weixin-clawbot` connects Muse to personal WeChat through Tencent's official WeChat ClawBot (iLink Bot) HTTP protocol (`https://ilinkai.weixin.qq.com`) and encrypted CDN (`https://novac2c.cdn.weixin.qq.com/c2c`).
- Helpers live in `~/workspace/custom-connectors/custom.weixin-clawbot/bin/`:
  - `wx.py`: `ping`, `get-updates`, `send-text`, `send-image`, `send-file`, `send-video`, `get-config`, `send-typing`, `download-media`, `notify-start`, `notify-stop`.
  - `wx_crypto.py`: AES-128-ECB + PKCS7 encryption/decryption (uses `cryptography` / `pycryptodome` / `openssl` CLI / built-in pure-Python fallback, zero required pip packages).

## Connect

Register the credential in Muse with `credentials.request_api_access`:

```json
{
  "provider": "weixin-clawbot",
  "auth_scheme": "api_key",
  "placement": "bearer_header",
  "api_hosts": ["ilinkai.weixin.qq.com"]
}
```

> If QR login returned a regional `base_url` host other than `ilinkai.weixin.qq.com`, include that bare hostname in `api_hosts` as well and set `"base_url"` in `~/workspace/weixin-relay/local.json`.

Verify connectivity with a non-destructive check:

```text
python3 ~/workspace/custom-connectors/custom.weixin-clawbot/bin/wx.py ping
```

## Credentials & Security

- The bot token is obtained via QR-code scan using `tools/wx_login.py` on the user's computer and entered ONLY into Muse's secure credential form.
- Never put a bot token, `context_token`, personal ID, or private memory in this repo, a script, or a log.
- Redirects are disabled (`NoRedirect`) on every authenticated request and CDN transfer.
- Every outbound API request sends `Authorization: Bearer <surrogate>`, `AuthorizationType: ilink_bot_token`, a fresh random base64 `X-WECHAT-UIN`, `iLink-App-Id: bot`, `iLink-App-ClientVersion`, and `base_info`.

## Protocol Rules & Limits

- **Direct 1-on-1 chat only**: WeChat ClawBot does not support group chats.
- **24-hour reply window & `context_token`**: Every inbound user message carries a `context_token`. Outbound replies MUST echo that `context_token` and are only accepted within 24 hours of the user's last message.
- **Single active poller**: Only one machine/process should poll a given ClawBot token at a time (otherwise `get_updates_buf` cursors conflict).
- **Stale token (`errcode = -14`)**: Means the ClawBot token expired or was replaced by a new QR scan. Re-run `tools/wx_login.py` and reconnect the credential in Muse.
- **Outbound media**: Supports text, image (`send-image`), file (`send-file`), and video (`send-video`) via AES-128-ECB encrypted CDN upload. Native bot voice bubbles are not reliably rendered by WeChat clients; send audio as a file via `send-file` when needed.
