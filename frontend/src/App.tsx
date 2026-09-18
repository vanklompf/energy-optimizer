import { useEffect, useState } from "react";
import { api, type AuthMeResponse } from "./api";
import NowView from "./views/NowView";
import "@fontsource-variable/public-sans";

export default function App() {
  const [auth, setAuth] = useState<AuthMeResponse | null>(null);

  useEffect(() => {
    let active = true;
    api
      .authMe()
      .then((me) => {
        if (active) setAuth(me);
      })
      .catch(() => {
        // When OIDC is off the endpoint still returns 200; 401 redirects via api.ts.
      });
    return () => {
      active = false;
    };
  }, []);

  const showLogout = Boolean(auth?.oidc_enabled && auth.authenticated);
  const displayName =
    auth?.user?.name || auth?.user?.preferred_username || auth?.user?.email || null;

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <img src="/favicon.svg" alt="" className="logo" width={24} height={24} />
          <span>PvOpti</span>
        </div>
        {showLogout && (
          <div className="auth-slot">
            {displayName && <span className="auth-user">{displayName}</span>}
            <a className="auth-logout" href="/auth/logout">
              Log out
            </a>
          </div>
        )}
      </header>
      <main className="content" id="main">
        <NowView />
      </main>
    </div>
  );
}
