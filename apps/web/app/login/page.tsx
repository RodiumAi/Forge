"use client";

/**
 * Sign in.
 *
 * Email, Google and GitHub are the ways to sign in. Confirming the address
 * creates the matching RodiumAI account, so this page has no "connect
 * RodiumAI" button. `?autostart=1` still opens RodiumAI OIDC: that is how
 * the Forge card on the RodiumAI dashboard opens the builder.
 */

import { Suspense, useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";

import { AuthCard, AuthDivider, AuthField, AuthLink } from "@/components/auth/AuthCard";
import { AuthCallbackScreen } from "@/components/auth/AuthCallbackScreen";
import { CheckInboxNotice } from "@/components/auth/CheckInboxNotice";
import { PasswordField } from "@/components/auth/PasswordField";
import { SocialButtons } from "@/components/auth/SocialButtons";
import { useTurnstile } from "@/components/auth/Turnstile";
import { Button } from "@/components/ui/Button";
import { Input } from "@/components/ui/Input";
import { ApiError, api, setToken } from "@/lib/api";
import { emailError, focusFirstInvalid, passwordError, useTouched } from "@/lib/auth-validation";
import { sanitizeReturnTo, startRodiumOAuth } from "@/lib/rodium-oauth";
import { clearSessionCache } from "@/lib/session-cache";
import { firebaseEnabled } from "@/lib/firebase";
import { useI18n } from "@/lib/i18n/I18nProvider";

type TokenResponse = { access_token: string; email_verified?: boolean };

/**
 * `useRef` resets on Strict Mode remount; a second autostart overwrites the
 * tab secret in sessionStorage while the first authorize URL is still in
 * flight → callback "OAuth state does not match this browser".
 */
let autostartArmed = false;

function LoginInner() {
  const router = useRouter();
  const params = useSearchParams();
  const { t } = useI18n();

  const [error, setError] = useState<string | null>(null);
  const [redirecting, setRedirecting] = useState(false);
  const [loading, setLoading] = useState(false);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  /**
   * The password was right but the address is unconfirmed. Held separately
   * from `error` so we can offer the resend rather than just scold.
   */
  const [needsVerification, setNeedsVerification] = useState<string | null>(null);
  /**
   * `null` while probing `/auth/features`. Opensource clones leave OIDC unset
   * → false (button hidden). Hosted / local with CLIENT_ID set → true.
   */
  const [rodiumAvailable, setRodiumAvailable] = useState<boolean | null>(null);

  const check = useTouched<"email" | "password">();
  const turnstile = useTurnstile();

  const autostart = params.get("autostart") === "1";

  function land() {
    window.location.assign(sanitizeReturnTo(params.get("next")) || "/dashboard");
  }

  async function loginWithRodium() {
    setRedirecting(true);
    setError(null);
    const result = await startRodiumOAuth({
      returnTo: sanitizeReturnTo(params.get("next")),
      unavailableHref: null,
      mode: autostart ? "redirect" : "popup",
      // Autostart: silent SSO with the dashboard cookie. Manual: force login
      // so a leftover RodiumAi session cannot bind the wrong Forge account.
      prompt: autostart ? null : "login",
    });
    if (result.ok) {
      // Popup mode navigates the opener; redirect mode leaves this page.
      return;
    }
    if (result.reason === "oidc_unavailable") {
      setRodiumAvailable(false);
      if (autostart) setError(t("loginRodiumOidcUnavailable"));
    } else if (result.reason === "cancelled") {
      // User closed the popup, not an error worth shouting about.
    } else if (result.error instanceof Error) {
      setError(result.error.message);
    } else if (result.reason === "error") {
      setError(t("errorGeneric"));
    }
    setRedirecting(false);
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    check.markSubmitted();
    const emailErrNow = emailError(email);
    const passErrNow = passwordError(password);
    if (emailErrNow || passErrNow) {
      focusFirstInvalid([
        ["login-email", emailErrNow],
        ["login-password", passErrNow],
      ]);
      return;
    }
    setLoading(true);
    setError(null);
    setNeedsVerification(null);
    try {
      const data = await api<TokenResponse>("/auth/login", {
        method: "POST",
        body: JSON.stringify({ email: email.trim(), password, turnstile_token: turnstile.token }),
      });
      setToken(data.access_token);
      land();
    } catch (err) {
      // 403 on this endpoint means one thing: correct credentials, address not
      // confirmed. Anything else is a real failure.
      if (err instanceof ApiError && err.status === 403) {
        setNeedsVerification(email.trim());
      } else {
        setError(err instanceof Error ? err.message : t("errorGeneric"));
      }
    } finally {
      turnstile.reset();
      setLoading(false);
    }
  }

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const features = await api<{ rodium_oidc?: boolean }>("/auth/features");
        if (!cancelled) setRodiumAvailable(Boolean(features.rodium_oidc));
      } catch {
        if (!cancelled) setRodiumAvailable(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!autostart || autostartArmed || rodiumAvailable !== true) return;
    autostartArmed = true;
    // Dashboard CTA must always run OIDC for the *current* RodiumAi session.
    // Keeping an existing forge_token short-circuits to the previous Forge
    // account and ignores the account just opened on rodiumai.io.
    setToken(null);
    clearSessionCache();
    void loginWithRodium();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- one-shot autostart after features probe
  }, [autostart, rodiumAvailable, router]);

  if (autostart && !error && rodiumAvailable !== false) {
    return <AuthCallbackScreen />;
  }

  const busy = loading || redirecting;

  if (needsVerification) {
    return (
      <AuthCard
        title={t("authCheckInboxTitle")}
        icon="mail"
        footer={
          <p className="f-auth-alt">
            <AuthLink onClick={() => setNeedsVerification(null)}>{t("authBackToLogin")}</AuthLink>
          </p>
        }
      >
        <CheckInboxNotice email={needsVerification} />
      </AuthCard>
    );
  }

  const emailErr = check.show("email") ? emailError(email) : null;
  const passErr = check.show("password") ? passwordError(password) : null;

  function goRegister() {
    const next = sanitizeReturnTo(params.get("next"));
    router.push(next ? `/register?next=${encodeURIComponent(next)}` : "/register");
  }

  return (
    <AuthCard title={t("loginTitle")} subtitle={t("authLoginSub")} error={error} legal>
      <SocialButtons onSuccess={land} onError={setError} disabled={busy} />
      {firebaseEnabled ? <AuthDivider /> : null}

      <form className="f-auth-form" noValidate onSubmit={(e) => void submit(e)}>
        <AuthField
          id="login-email"
          label={t("email")}
          error={emailErr ? t(emailErr) : null}
        >
          <Input
            type="email"
            inputMode="email"
            autoComplete="email"
            autoCapitalize="none"
            spellCheck={false}
            required
            placeholder={t("authEmailPlaceholder")}
            value={email}
            disabled={busy}
            onChange={(e) => setEmail(e.target.value)}
            onBlur={() => check.touch("email")}
          />
        </AuthField>

        <PasswordField
          id="login-password"
          label={t("password")}
          autoComplete="current-password"
          value={password}
          onChange={setPassword}
          onBlur={() => check.touch("password")}
          disabled={busy}
          error={passErr ? t(passErr) : null}
          aside={<AuthLink onClick={() => router.push("/forgot-password")}>{t("authForgotPassword")}</AuthLink>}
        />

        {turnstile.widget}

        <Button type="submit" size="lg" block loading={loading} disabled={busy || !turnstile.ready}>
          {loading ? t("authWorking") : t("authSignInCta")}
        </Button>
      </form>

      <p className="f-auth-alt">
        {t("authNoAccount")} <AuthLink onClick={goRegister}>{t("authSignUpCta")}</AuthLink>
      </p>
    </AuthCard>
  );
}

export default function LoginPage() {
  return (
    <Suspense fallback={<AuthCallbackScreen />}>
      <LoginInner />
    </Suspense>
  );
}
