# Visitor address behind the dashboard proxy

Sign-in limits, OAuth limits and the notice about a new sign-in address need the visitor's own address. All traffic reaches the API and MCP services through the dashboard container, so both must be told to believe that container.

## Setting for the production deploy file

`docker-compose.yml` in this repository already has it. A separate deploy file needs the same line for **both** the API and the MCP container:

```
LYNEWRIGHT_TRUSTED_PROXY_HOSTS=dashboard
```

Use the name or address under which the dashboard container is reachable **from that container** (several are separated by commas). It must be the same value the API container already has. The dashboard must use the `docker/dashboard.conf` of the same version, which sends the address for the OAuth pages.

Check from inside the MCP container; it must print the dashboard's address:

```bash
python -c "from app.services.client_address import trusted_proxy_addresses as t; print(t())"
```

## If the setting is missing

Nothing breaks and nobody can fake an address. The MCP service then sees every visitor as the dashboard container, so all visitors share one OAuth limit.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `LYNEWRIGHT_MCP_MAX_REGISTERED_APPS` | 1000 | How many AI apps may be registered. At the limit, the oldest ones that nobody connected and that are over an hour old make room. |
| `LYNEWRIGHT_MCP_UNUSED_APP_DAYS` | 7 | Days until a registration nobody connected is removed. Apps a person approved are never removed. |
