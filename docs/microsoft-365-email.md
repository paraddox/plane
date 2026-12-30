# Outbound Microsoft 365 mail

One sender per Plane instance. Plane sends existing mail (including invitations, sign-in
codes, password resets and subscribed work-item updates) through Microsoft Graph or SMTP.
It does not read the mailbox, process replies or send existing users an activation on setup.

## Prepare the mailbox

1. Ask your Microsoft 365 administrator for a dedicated Exchange Online mailbox. Use a
   mailbox whose sign-in name (UPN) matches its primary email address, not an alias.
2. In [Microsoft Entra](https://entra.microsoft.com/), create a **single-tenant** app
   registration, e.g. **Plane Mail**. No redirect URL, mailbox password or client secret
   is needed. Copy the **Directory (tenant) ID** and **Application (client) ID**.
3. Under **Enterprise applications**, find that application and copy its **Object ID**
   for Exchange. This is the service principal ID, **not** the app registration's Object ID.
4. In Plane, open **Instance admin > Email > Delivery > Microsoft 365** (`/god-mode/email/`).
   Choose the expiry date (midnight UTC at the start of that date), generate the certificate
   and download the public certificate. Upload the `.cer` under the app registration's
   **Certificates & secrets > Certificates**. Generating a certificate does not enable mail.

Plane stores the private key encrypted with the instance secret. Keep the same stable,
private `SECRET_KEY` on the API and workers. Protect database backups and keep the secret
separate. Use the default `SKIP_ENV_VAR=1` for admin-managed delivery; `0` uses environment
SMTP. Graph needs outbound HTTPS access to Microsoft sign-in and Graph, not an inbound
mail port or webhook. The built-in certificate is self-signed. For deployment, review
[Microsoft's certificate guidance](https://learn.microsoft.com/en-us/entra/identity-platform/how-to-add-credentials):
Microsoft recommends CA-issued credentials managed in Key Vault for production.
This setup does not provision Key Vault.

## Grant send access to this mailbox only

Use [Exchange Online application RBAC](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac).
Do **not** also grant tenant-wide Graph `Mail.Send` in Entra. These grants are additive,
and Exchange's test command does not detect extra Entra permissions. No read permission
is necessary.

An Exchange administrator can run the following in Exchange Online PowerShell for a
new application. Replace the sample mailbox and IDs. Check the mailbox and object ID
before creating the scope. Reuse an existing Exchange service principal for the same app.

```powershell
Connect-ExchangeOnline
$appId = '<application-client-id>'
$principal = '<enterprise-application-object-id>'
$sender = Get-EXOMailbox -Identity 'plane@example.org' -ErrorAction Stop
$sender | Format-List UserPrincipalName,PrimarySmtpAddress,ExternalDirectoryObjectId
$recipientId = [guid]::Parse($sender.ExternalDirectoryObjectId)
New-ServicePrincipal -AppId $appId -ObjectId $principal -DisplayName 'Plane Mail' -ErrorAction Stop
New-ManagementScope -Name 'Plane sender' -RecipientRestrictionFilter "ExternalDirectoryObjectId -eq '$recipientId'" -ErrorAction Stop
New-ManagementRoleAssignment -Name 'Plane outbound mail' -App $principal -Role 'Application Mail.Send' -CustomResourceScope 'Plane sender'
Test-ServicePrincipalAuthorization -Identity $principal -Resource $sender.UserPrincipalName
Test-ServicePrincipalAuthorization -Identity $principal -Resource 'another-existing-mailbox@example.org'
```

Check that the send role is in scope for the sender and **not** for the other mailbox.
[Exchange supports filtering by external directory ID](https://learn.microsoft.com/en-us/powershell/exchange/recipientfilter-properties#externaldirectoryobjectid).
Allow Exchange permissions to propagate before testing.

## Test, enable and rotate

- Fill in the two IDs and sender in Plane. **Test connection** asks Entra for an app token.
  This sends no mail and does not prove the mailbox grant.
- **Send test email** sends one real message to the address you enter, even if delivery
  is off. Start with your own inbox. [Graph acceptance](https://learn.microsoft.com/en-us/graph/api/user-sendmail)
  does not guarantee delivery. Check the inbox and Sent Items before retrying.
- **Enable Microsoft 365** authenticates and switches future delivery. Switching providers
  removes the previously active provider's credentials. Per-user notification preferences
  still apply. Sign-in methods are configured separately under **Authentication**.
- Before expiry, generate a new certificate, register it on the **same** app, test the
  pending certificate, then **Save changes**. The active certificate works until you
  switch or it expires. Remove the old certificate from Entra after verification.
  **Disable email** clears the active and pending credentials in Plane, not in Entra.

## Optional email two-step verification

This instance-wide setting is off by default. It protects password sign-ins to Plane,
Spaces and instance administration. It does not change existing sessions, external
identity providers or API keys. An email code helps against a leaked password alone,
but not a compromised inbox or phishing. It is not a
[NIST-approved out-of-band authenticator](https://pages.nist.gov/800-63-4/sp800-63b.html#sec3-1-3).

1. Run the normal database migrations, serve Plane over HTTPS, and use the same
   `SECRET_KEY`, PostgreSQL and Redis on all API replicas. Enable and test delivery
   through Microsoft 365 or SMTP. Verify that users and admins can access their
   account inboxes, and that passwordless users can set passwords before switching.
2. In **Instance admin > Authentication**, enable **Passwords** and turn off
   **Unique codes** (the passwordless login method). Under **Email two-step
   verification**, select **Send setup code**, then enter the code from your
   own inbox and select **Enable verification**. Keep the current admin session
   open and test a new sign-in in a private window.
3. After the password, enter the six-digit code in the browser that requested it.
   The code expires ten minutes after the first request. Resending replaces the
   code for that sign-in without resetting its expiry or failed-attempt count.
   A failed delivery never completes sign-in.

**Trust this browser** is unchecked by default. Checking it skips only the email
step at future sign-ins, not the password. Trust belongs to the account and browser
profile, not the whole machine. Instance admin trust is separate. Clearing cookies,
changing the password or email, or disabling and re-enabling the policy requires
verification again. The cookie renews on sign-in for up to
[400 days](https://developer.chrome.com/blog/cookie-max-age-expires); browsers can
discard it sooner. Use **Profile settings > Security > Forget trusted browsers**
to revoke trust everywhere for your account without ending active sessions.

To turn the policy off, confirm a fresh code in **Authentication** before disabling
mail. If delivery fails, restore the provider first, using an existing admin session
or a trusted admin browser. Without either, the instance operator must restore mail
access. There is no password-only fallback for an untrusted browser.

## Optional activation emails

The [Monday importer](../tools/monday-import/README.md) never sends mail. For manual
distribution, continue using its private output. Alternatively, in **Email > Account
activations**, choose the matching `activation-links.json` from the target instance.
Only the signed receipt is submitted, not the file's password links. Keep the file private.

Review the site, workspace, eligible accounts and exclusions. Nothing is selected by
default. Local HTTP deployments support preview only. Sending requires the intended
public HTTPS app URL, email/password sign-in and configured delivery. Select recipients,
review the exact list, then explicitly send. Plane rechecks account identity, sign-in
history, membership and roles, and generates a fresh link at send time. A first-password
link is valid for 14 days or until the account is claimed. Ordinary password resets
and the shared activation resend cooldown each remain one hour. The browser submits
one address at a time; keep the page open.
If a request fails, check Sent Items before reviewing remaining recipients.

Workspace and project invitations also expire 14 days after creation. Editing a role
or message does not restart the clock. After expiry, invite the person again to
issue a new link. The old link stays inactive.
