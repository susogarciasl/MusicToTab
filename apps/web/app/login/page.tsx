"use client";

import Script from "next/script";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { AUTH_DISABLED, apiFetch } from "../../lib/api";

interface GoogleConfig {
  enabled: boolean;
  client_id: string | null;
}

interface GoogleCredentialResponse {
  credential: string;
}

let activeGoogleCredentialHandler:
  | ((response: GoogleCredentialResponse) => void)
  | null = null;
let initializedGoogleClientId: string | null = null;

function dispatchGoogleCredential(response: GoogleCredentialResponse) {
  activeGoogleCredentialHandler?.(response);
}

declare global {
  interface Window {
    google?: {
      accounts: {
        id: {
          initialize: (options: {
            client_id: string;
            callback: (response: GoogleCredentialResponse) => void;
            cancel_on_tap_outside?: boolean;
          }) => void;
          renderButton: (
            parent: HTMLElement,
            options: Record<string, string | number | boolean>,
          ) => void;
          cancel: () => void;
        };
      };
    };
  }
}

export default function LoginPage() {
  const router = useRouter();
  const buttonRef = useRef<HTMLDivElement>(null);
  const [config, setConfig] = useState<GoogleConfig | null>(null);
  const [scriptReady, setScriptReady] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (AUTH_DISABLED) {
      router.replace("/projects");
      return;
    }
    apiFetch<GoogleConfig>("/v1/auth/google/config")
      .then(setConfig)
      .catch((err) => {
        setError(err instanceof Error ? err.message : "Could not load Google sign-in");
      });
  }, [router]);

  useEffect(() => {
    // `next/script` conserva el script entre navegaciones. Al volver a /login su evento de
    // carga no vuelve a dispararse, pero Google ya puede estar disponible en `window`.
    if (window.google?.accounts?.id) {
      setScriptReady(true);
    }
  }, []);

  const handleCredential = useCallback(
    async ({ credential }: GoogleCredentialResponse) => {
      setBusy(true);
      setError(null);
      try {
        await apiFetch("/v1/auth/google", {
          method: "POST",
          body: JSON.stringify({ credential }),
        });
        router.replace("/projects");
      } catch (err) {
        setError(err instanceof Error ? err.message : "Google sign-in failed");
      } finally {
        setBusy(false);
      }
    },
    [router],
  );

  useEffect(() => {
    if (
      !scriptReady ||
      !config?.enabled ||
      !config.client_id ||
      !window.google ||
      !buttonRef.current
    ) {
      return;
    }
    const parent = buttonRef.current;
    const googleId = window.google.accounts.id;
    activeGoogleCredentialHandler = handleCredential;
    parent.replaceChildren();
    if (initializedGoogleClientId !== config.client_id) {
      googleId.initialize({
        client_id: config.client_id,
        callback: dispatchGoogleCredential,
        cancel_on_tap_outside: true,
      });
      initializedGoogleClientId = config.client_id;
    }
    googleId.renderButton(parent, {
      type: "standard",
      theme: "filled_black",
      size: "large",
      shape: "rectangular",
      text: "continue_with",
      logo_alignment: "left",
      width: Math.min(360, Math.max(220, parent.clientWidth)),
    });
    return () => {
      if (activeGoogleCredentialHandler === handleCredential) {
        activeGoogleCredentialHandler = null;
      }
      googleId.cancel();
    };
  }, [config, handleCredential, scriptReady]);

  if (AUTH_DISABLED) return <p>Loading…</p>;

  return (
    <main className="login-shell">
      {/* onReady también se ejecuta al remontar el componente con el script ya cargado. */}
      <Script
        src="https://accounts.google.com/gsi/client"
        strategy="afterInteractive"
        onReady={() => setScriptReady(true)}
        onError={() => setError("Google sign-in could not be loaded")}
      />
      <section className="login-card" aria-labelledby="login-title">
        <span className="login-eyebrow">MUSICTOTAB ACCOUNT</span>
        <h1 id="login-title">Sign in</h1>
        <p>Continue with Google to access your private projects from desktop or mobile.</p>
        <div className={`google-signin-slot${busy ? " is-busy" : ""}`} ref={buttonRef}>
          {!scriptReady && <span>Loading Google sign-in…</span>}
        </div>
        {config && !config.enabled && (
          <p className="login-error" role="alert">
            Google sign-in is not configured on this server.
          </p>
        )}
        {error && (
          <p className="login-error" role="alert">
            {error}
          </p>
        )}
        <div className="login-privacy">
          <strong>Your workspace stays private</strong>
          <span>
            Every account sees only its own projects. Demo projects are copied on first sign-in.
          </span>
        </div>
        <nav className="login-legal" aria-label="Legal links">
          <Link href="/privacy">Privacy Policy</Link>
          <Link href="/terms">Terms of Service</Link>
        </nav>
      </section>
    </main>
  );
}
