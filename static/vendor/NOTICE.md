# Vendored third-party browser libraries (self-hosted so Konferans does not depend on a CDN)

| File | Package | Version | License | Source |
|---|---|---|---|---|
| simplepeer-9.11.1.min.js | simple-peer | 9.11.1 | MIT | https://www.npmjs.com/package/simple-peer (file `simplepeer.min.js`) |
| socket.io-4.0.1.js | socket.io-client | 4.0.1 | MIT | https://www.npmjs.com/package/socket.io-client (file `dist/socket.io.js`) |

Both are the exact versions the Konferans room page loaded from cdnjs.cloudflare.com. The page loads these local copies
first and falls back to the CDN only if a local file is missing. To update: replace the file and the version in this table.
