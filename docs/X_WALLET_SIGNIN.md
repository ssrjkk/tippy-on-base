# Optional X and wallet sign-in

Tippy still uses Telegram to create the initial profile and to link its first
wallet. After an owner links X from that signed-in profile, they can sign in on
the web using the same X account and wallet without opening Telegram.

1. Register a confidential OAuth 2.0 web app in the X Developer Console. Allow
   the exact public HTTPS callback `/api/auth/x/callback` on your Tippy origin.
2. Set `X_OAUTH_CLIENT_ID`, `X_OAUTH_CLIENT_SECRET`, and
   `X_OAUTH_REDIRECT_URI` on the server. Do not add the secret to Pages, Git, or
   the browser build. Keep all variables unset to leave the feature disabled.
3. On a staging instance, sign in via Telegram and link a test wallet. In the
   balance panel, choose “Привязать X”. Sign out, then “Войти через X и кошелёк”
   and sign the login message with the same wallet. This is not a transfer.
4. Verify that the wrong wallet, a replayed callback, and an X account already
   linked to a different profile are rejected. Do not authorize real customer
   accounts or move funds in staging.

X tokens are used only to resolve the stable provider ID and are not stored.
Changing the linked wallet invalidates X sign-in against the old association.
A matching X username by itself never links an account or grants access.

Official setup: [X OAuth 2.0 authorization code with PKCE](https://docs.x.com/fundamentals/authentication/oauth-2-0/authorization-code)
and [Get my user](https://docs.x.com/x-api/users/get-my-user).
