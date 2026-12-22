# scripts

`client_script.py` manages client API keys in the DynamoDB API keys table. `client_id` is the table's partition key, so each client has one key at a time.

## Requirements

- [uv](https://docs.astral.sh/uv/), or Python 3.10+ with `boto3` (then use `python` instead of `uv run`)
- AWS credentials for a principal allowed past the table's VPC-only policy: account root, or an ARN listed in the Terraform variable `admin_principal_arns`

| Variable         | Default          |
| ---------------- | ---------------- |
| `AWS_REGION`     | `eu-central-1`   |
| `API_KEYS_TABLE` | `agents_APIKeys` |

## Usage

Run from the repository root.

```bash
# Create a client (webhook is optional)
uv run scripts/client_script.py --generate --client-id "ClientName" --webhook-url "https://api.client.com/webhook"

# New key for an existing client; re-activates it and keeps the webhook
uv run scripts/client_script.py --rotate --client-id "ClientName"

# Same, and replace the webhook URL and secret
uv run scripts/client_script.py --rotate --client-id "ClientName" --webhook-url "https://api.client.com/webhook"

# Revoke a key; the record is scheduled for deletion in 90 days
uv run scripts/client_script.py --deactivate --key "ak_live_..."
```

Exit codes: `0` success, `1` operation failed, `2` invalid arguments.

## Rules

- `--client-id`: up to 128 characters of letters, digits, `_` or `-`.
- `--webhook-url`: `https`, up to 2048 characters, ASCII without spaces, no embedded credentials, no non-public IP address.
- The API key and webhook secret are printed once. The key is stored only as a SHA-256 hash; the webhook secret is stored so the delivery Lambda can sign requests.

## Limitations

- `--deactivate` needs the raw key. If it is lost or unknown, run `--rotate` (the old key stops working), then deactivate the new key.
- `--key` ends up in shell history and the process list.
- A key created seconds ago may be reported as not found because the lookup index lags. Retry.
- Running `--deactivate` again restarts the 90-day countdown.
- A webhook can be replaced but not removed.
- Webhook hostnames are not resolved here. The delivery Lambda does that and drops URLs that point to non-public addresses.

## Tests

```bash
cd scripts && uv run --locked pytest -v
```
