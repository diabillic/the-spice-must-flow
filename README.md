# The Spice Must Flow

One monthly cost picture for the house: electric (PSEG Long Island), gas (National Grid) and water
(Liberty, New York Water), each on its own line with the bills that arrived and the calculated cost
of the month, then the total. It also watches the water meter for leaks.

Read-only everywhere: it never pays, changes or deletes anything at a utility or in the mailbox.

| Utility | Where it comes from |
|---|---|
| Electric | PSEG's bill emails (PDF attached) in a Microsoft 365 shared mailbox, read through Microsoft Graph |
| Gas | National Grid bills, with boiler run time from sensi-agent for the heating estimate |
| Water | The meter's readings from EyeOnWater, priced at Liberty's published rates |

Settings are in `.env.example`. `python -m spice_must_flow check water|bills|gas` reads one source
once and prints only shapes and totals.

## What it posts

- **On the 1st at 9 AM:** last month, one line per utility: the bills that arrived and the calculated
  cost of the calendar month, then the totals. A missing source says why, and the total says what it's
  without. If a later PSEG bill moves last month's electric figure by a dollar or more, a correction follows.
- **New bills:** electric and gas, as they arrive.
- **Sundays at 8 AM:** last week's heating hours and gas cost.
- **Possible water leaks:** the meter's own leak flag, water used in every one of the last 24 hours, or a
  day far above normal (`LEAK_SPIKE_FACTOR` times the 30-day median and `LEAK_SPIKE_MIN_GAL` more). Each is
  said once, and once more when it's over.
- **Problems:** a refused login, a source that stops answering, the Graph secret expiring (30 days ahead).

## Where the numbers come from

- **Water** usage is the meter's register (its running total), never EyeOnWater's per-hour figures,
  which didn't add up when checked. Dollars are gallons priced at `LIBERTY_RATES`, which you take from
  Liberty's current tariff; when `LIBERTY_RATES_URL` changes, you're told to check them.
- **Gas** heating is the boiler's run time times a burn rate worked out from each bill. Run time comes
  from a separate thermostat agent's `sensi_runtime` tool over the agent bus (`SENSI_BUS_URL`). When it
  can't be reached the report says so rather than showing $0 of heat. National Grid has no official API:
  this uses the community py-nationalgrid library, which signs in as you.
- **Electric** is PSEG's bill emails. The portal can't be read automatically (its sign-in needs a
  reCAPTCHA), so the bills are forwarded to a mailbox and read from there.

## Mailbox access (Microsoft 365)

The app gets access to one mailbox only, granted by Exchange, never tenant-wide:

1. **Entra:** register a single-tenant app and add a client secret. Add **no** API permissions: an Entra
   Mail.Read grant would cover every mailbox, and Exchange can only add to it, never narrow it.
2. **Exchange Online PowerShell:**
   - `New-ServicePrincipal -AppId <client id> -ObjectId <Enterprise application object id> -DisplayName "The Spice Must Flow"`
   - `New-ManagementScope -Name "Bills mailbox" -RecipientRestrictionFilter "PrimarySmtpAddress -eq '<mailbox>'"`
   - `New-ManagementRoleAssignment -App <client id> -Role "Application Mail.Read" -CustomResourceScope "Bills mailbox"`
   - Check with `Test-ServicePrincipalAuthorization -Identity <client id> -Resource <mailbox>`: in scope for
     that mailbox, out of scope for any other. A new assignment can take up to 2 hours to apply.
3. Set `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID`, `GRAPH_CLIENT_SECRET`, `GRAPH_SECRET_EXPIRES`, `BILLS_MAILBOX`
   and `PSEG_SENDER`. If PSEG password-protects the bill PDF, also set the secret `PSEG_PDF_PASSWORD`;
   a locked bill is held and read on the next look once the password works. If the bills are forwarded
   into the mailbox rather than redirected, set `BILLS_FORWARDER` to the forwarding address: a forward
   counts only when its quoted From: line is PSEG's address.

The agent only ever sends GET requests to Graph (and the token request), only to Microsoft's hosts.

## Deployment

The workflow tests on every push and deploys `main` to a Docker host over SSH once the repo variable
`AGENT_HOST` is set (`PRIORITY` picks the runner, `BUS_HOST_PORT` publishes the agent bus). Every setting
in `.env.example` comes from a repo variable or secret of the same name; secrets are marked there.

## Agent bus tools (read-only)

| Tool | Returns |
|---|---|
| `spice_month` | One month: each utility's bills and calculated cost, and the totals |
| `spice_bills` | Recent electric or gas bills |
| `spice_water` | Gallons per day |
| `spice_leaks` | Possible leaks now, and any meter flags that are on |
| `spice_gas_cost` | Heating hours, therms and cost over recent days, with the bills behind them |
| `agent_status` | Revision, uptime and open problems |
