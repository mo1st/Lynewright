# Users and sign-in

On the first start, Lynewright creates the bootstrap administrator when both `LYNEWRIGHT_BOOTSTRAP_EMAIL` and `LYNEWRIGHT_BOOTSTRAP_PASSWORD` are set. These values are only used to create that account; keep them out of source control and remove them from the runtime environment afterward.

Admins add, disable, and manage accounts in **Settings → Users**. Users can change their own sign-in email or password from **Account** in the account menu. A current password is required for either self-service change. Password changes and email changes sign out other sessions; changing an email does not send a verification message.

If an account is disabled, an administrator must re-enable it from **Settings → Users**. The sign-in page gives the same answer for a wrong password, an unknown email and a disabled account; the reason is in the application log.

## AI apps and a stolen password

A password change signs out other browsers, but AI apps stay connected. When you change a password because somebody may know it, also choose to disconnect your AI apps. This ends the connections you approved and turns off the access keys you created. Apps of other people keep working. The same choice exists for signing out everywhere.

An access key for an AI app can have an end date. Without one it works until it is turned off or deleted.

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
