import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { apiFetch } from "../api";
import { useTheme, type AppTheme } from "../theme/ThemeContext";

type Note = {
  id: number;
  title: string;
  message: string;
  link_path: string;
  payment_id: number | null;
  is_read: boolean;
  created_at: string;
};

function triggerClass(theme: AppTheme, open: boolean): string {
  const base = "inline-flex h-9 items-center gap-1 whitespace-nowrap rounded-md px-3.5 text-sm font-medium leading-none";
  if (theme === "light") {
    return `${base} ${open ? "bg-slate-800 text-white" : "text-slate-600 hover:bg-slate-200 hover:text-slate-900"}`;
  }
  if (theme === "grey") {
    return `${base} ${open ? "bg-zinc-700 text-white" : "text-zinc-600 hover:bg-zinc-300/80 hover:text-zinc-900"}`;
  }
  return `${base} ${open ? "bg-slate-800 text-white" : "text-slate-300 hover:bg-slate-800/80 hover:text-white"}`;
}

function panelClass(theme: AppTheme): string {
  const box =
    "max-h-[min(24rem,calc(100vh-4.5rem))] w-[22rem] max-w-[min(22rem,calc(100vw-1rem))] overflow-y-auto overflow-x-hidden whitespace-normal rounded-lg py-1 shadow-md";
  if (theme === "light") return `${box} border border-slate-200 bg-white`;
  if (theme === "grey") return `${box} border border-zinc-300 bg-zinc-50`;
  return `${box} border border-slate-700 bg-slate-900 shadow-lg`;
}

function itemClass(theme: AppTheme, isRead: boolean): string {
  const base = "block w-full border-b px-3.5 py-2.5 text-left text-sm last:border-b-0";
  if (theme === "light") {
    return `${base} border-slate-100 ${isRead ? "text-slate-500" : "text-slate-900"} hover:bg-slate-100`;
  }
  if (theme === "grey") {
    return `${base} border-zinc-200 ${isRead ? "text-zinc-500" : "text-zinc-900"} hover:bg-zinc-200/80`;
  }
  return `${base} border-slate-800 ${isRead ? "text-slate-400" : "text-slate-100"} hover:bg-slate-800`;
}

function messageClass(theme: AppTheme): string {
  if (theme === "light") return "mt-0.5 text-xs font-normal text-slate-500 line-clamp-2";
  if (theme === "grey") return "mt-0.5 text-xs font-normal text-zinc-500 line-clamp-2";
  return "mt-0.5 text-xs font-normal text-slate-500 line-clamp-2";
}

function actionClass(theme: AppTheme): string {
  if (theme === "light") return "mt-1 text-xs font-medium text-brand-700";
  if (theme === "grey") return "mt-1 text-xs font-medium text-brand-700";
  return "mt-1 text-xs font-medium text-sky-300";
}

function emptyClass(theme: AppTheme): string {
  if (theme === "light") return "px-3.5 py-3 text-sm text-slate-500";
  if (theme === "grey") return "px-3.5 py-3 text-sm text-zinc-500";
  return "px-3.5 py-3 text-sm text-slate-500";
}

/**
 * Alerts menu. Uses position:fixed so the panel is not laid out inside the
 * header nav flex row (overflow-x-auto would otherwise stretch it in-flow).
 */
export default function AdminNotificationsNav() {
  const { theme } = useTheme();
  const loc = useLocation();
  const [open, setOpen] = useState(false);
  const [rows, setRows] = useState<Note[]>([]);
  const [menuPos, setMenuPos] = useState<{ top: number; right: number }>({ top: 0, right: 0 });
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);

  function updateMenuPosition() {
    const el = triggerRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    setMenuPos({
      top: rect.bottom + 4,
      right: Math.max(8, window.innerWidth - rect.right),
    });
  }

  useEffect(() => {
    if (!localStorage.getItem("fir_admin_token")) return;
    let cancelled = false;
    (async () => {
      try {
        const data = await apiFetch<Note[]>("/admin/notifications", { token: "admin" });
        if (!cancelled) setRows(data);
      } catch {
        if (!cancelled) setRows([]);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [loc.pathname]);

  useEffect(() => {
    setOpen(false);
  }, [loc.pathname]);

  useLayoutEffect(() => {
    if (!open) return;
    updateMenuPosition();
    function onResize() {
      updateMenuPosition();
    }
    window.addEventListener("resize", onResize);
    window.addEventListener("scroll", onResize, true);
    return () => {
      window.removeEventListener("resize", onResize);
      window.removeEventListener("scroll", onResize, true);
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    function onPointerDown(e: MouseEvent) {
      if (!rootRef.current?.contains(e.target as Node)) {
        setOpen(false);
      }
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") setOpen(false);
    }
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const unread = rows.filter((r) => !r.is_read).length;

  async function markRead(id: number) {
    try {
      await apiFetch(`/admin/notifications/${id}/read`, { token: "admin", method: "POST", body: "{}" });
      setRows((prev) => prev.map((r) => (r.id === id ? { ...r, is_read: true } : r)));
    } catch {
      /* keep unread */
    }
  }

  return (
    <div ref={rootRef} className="relative shrink-0">
      <button
        ref={triggerRef}
        type="button"
        className={triggerClass(theme, open)}
        onClick={() => {
          updateMenuPosition();
          setOpen((v) => !v);
        }}
        aria-expanded={open}
        aria-haspopup="menu"
      >
        Alerts{unread > 0 ? ` (${unread})` : ""}
        <span aria-hidden className="text-[0.65rem] leading-none opacity-80">
          ▾
        </span>
      </button>
      {open ? (
        <div className="z-50" style={{ position: "fixed", top: menuPos.top, right: menuPos.right }}>
          <div role="menu" aria-label="Alerts" className={panelClass(theme)}>
            {rows.length === 0 && <p className={emptyClass(theme)}>No notifications.</p>}
            {rows.slice(0, 12).map((n) => (
              <Link
                key={n.id}
                to={n.link_path}
                role="menuitem"
                className={itemClass(theme, n.is_read)}
                onClick={() => {
                  setOpen(false);
                  if (!n.is_read) void markRead(n.id);
                }}
              >
                <p className={n.is_read ? "font-medium" : "font-semibold"}>{n.title}</p>
                <p className={messageClass(theme)}>{n.message}</p>
                <p className={actionClass(theme)}>View payment</p>
              </Link>
            ))}
          </div>
        </div>
      ) : null}
    </div>
  );
}
