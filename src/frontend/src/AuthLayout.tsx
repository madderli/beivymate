import { type ReactNode } from "react";
import { useTimeGreeting } from "./useTimeGreeting";
import { Brand } from "./components";
import "./auth.css";

export function AuthLayout({ children }: { children: ReactNode }) {
  const greeting = useTimeGreeting();
  return (
    <main className="oa-auth">
      <aside className="oa-brand-panel" aria-label="OmniAlba 品牌问候">
        <header className="oa-brand-head">
          <Brand />
          <p className="oa-partner">YOUR EVERYDAY WORK PARTNER</p>
        </header>
        <div className="oa-brand-spacer" />
        <div className="oa-brand-copy">
          <div>
            <p className="oa-greeting-en">{greeting[0]}</p>
            <p className="oa-greeting-cn">{greeting[1]}，欢迎回来</p>
          </div>
          <div className="oa-slogan">
            <p className="oa-slogan-cn">每个清晨，我来搭把手</p>
            <p className="oa-slogan-en">Every dawn, a helping hand</p>
          </div>
        </div>
        <p className="oa-brand-foot">
          © {new Date().getFullYear()} OmniAlba · 每一个清晨
        </p>
      </aside>
      <section className="oa-auth-panel" aria-label="账户登录">
        <div className="oa-stage">{children}</div>
      </section>
    </main>
  );
}
