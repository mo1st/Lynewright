# Users and sign-in

On the first start, Lynewright creates the bootstrap administrator when both `LYNEWRIGHT_BOOTSTRAP_EMAIL` and `LYNEWRIGHT_BOOTSTRAP_PASSWORD` are set. These values are only used to create that account; keep them out of source control and remove them from the runtime environment afterward.

Admins add, disable, and manage accounts in **Settings → Users**. Users can change their own sign-in email or password from **Account** in the account menu. A current password is required for either self-service change. Password changes and email changes sign out other sessions; changing an email does not send a verification message.

If an account is disabled, an administrator must re-enable it from **Settings → Users**. The sign-in page gives the same answer for a wrong password, an unknown email and a disabled account; the reason is in the application log.

## AI apps and a stolen password

A password change signs out other browsers, but AI apps stay connected. When you change a password because somebody may know it, also choose to disconnect your AI apps. This ends the connections you approved and turns off the access keys you created. Apps of other people keep working. The same choice exists for signing out everywhere.

An access key for an AI app can have an end date. Without one it works until it is turned off or deleted.

## Credentials and workspaces

People have a role on this server and a role in each workspace. Only an administrator of the server can create a workspace. Set `LYNEWRIGHT_USERS_CREATE_WORKSPACES=1` to let everyone do it.

Stored credentials belong to the server. Its administrators can use each of them in every workspace. To let the people of a workspace connect one themselves, open **Settings → Credentials**, press **Who may use it** and tick the workspace. Tick only workspaces that you trust with the value: somebody who can connect a credential to their own service or app can find out what it is.

Only an administrator of the server can delete stored credentials. When other people remove an integration, its credentials stay, and they see only the names that their workspace may use.

Connections that exist already keep working after an update. Somebody who is not an administrator cannot add another credential to them or give them a new address. If other people set up connections on your server before version 0.2.0, look through them once.

## Limits and notices

Sign-in attempts are counted for five minutes: per address, per account from one address, and per account from everywhere together. The last limit does not apply at an address the person has already signed in from, so somebody guessing elsewhere cannot lock them out.

A sign-in from an address not used before sends a short message to the linked chat of a project the person belongs to. To send it somewhere else, add a notification route for the event `security`.

| Setting | Default | Meaning |
|---|---|---|
| `LYNEWRIGHT_LOGIN_RATE_LIMIT_PER_IP` | 30 | Attempts from one address |
| `LYNEWRIGHT_LOGIN_RATE_LIMIT_PER_ACCOUNT` | 10 | Attempts for one account from one address |
| `LYNEWRIGHT_LOGIN_RATE_LIMIT_PER_ACCOUNT_TOTAL` | 60 | Attempts for one account from all new addresses together |
| `LYNEWRIGHT_SIGN_IN_NOTICE_ENABLED` | 1 | Send the message about a new address |
| `LYNEWRIGHT_SIGN_IN_ADDRESS_MEMORY_DAYS` | 90 | Days an unused address is remembered |

These need the visitor's real address: see [Visitor address behind the dashboard proxy](operations/visitor-address-behind-the-proxy.md).
