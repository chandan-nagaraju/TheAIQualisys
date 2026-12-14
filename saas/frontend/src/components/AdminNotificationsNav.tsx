import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { apiFetch } from "../api";

type Note = {
  id: number;
  title: string;
  message: string;
  link_path: string;
  payment_id: number | null;
  is_read: boolean;
  created_at: string;
};

/**
 * Alerts menu. Uses position:fixed so the panel is not laid out inside the
 * header nav flex row (overflow-x-auto would otherwise stretch it in-flow).
 */
export default function AdminNotificationsNav() {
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
      top: rect.bottom,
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
        className="inline-flex h-9 items-center whitespace-nowrap rounded-md px-3.5 text-sm font-medium text-slate-300 hover:bg-slate-800/80 hover:text-white"
        onClick={() => {
          updateMenuPosition();
          setOpen((v) => !v);
        }}
        aria-expanded={open}
        aria-haspopup="menu"
      >
        Alerts{unread > 0 ? ` (${unread})` : ""}
      </button>
      {open ? (
        <div
          className="z-50 pt-1"
          style={{ position: "fixed", top: menuPos.top, right: menuPos.right }}
        >
          <div
            role="menu"
            aria-label="Alerts"
            className="max-h-[min(24rem,calc(100vh-4rem))] w-[22rem] max-w-[min(22rem,calc(100vw-1rem))] overflow-y-auto whitespace-normal rounded-lg border border-slate-700 bg-slate-900 py-1 shadow-lg"
          >
            {rows.length === 0 && <p className="px-3.5 py-3 text-sm text-slate-500">No notifications.</p>}
            {rows.slice(0, 12).map((n) => (
              <Link
                key={n.id}
                to={n.link_path}
                role="menuitem"
                className={`block px-3.5 py-2 text-left text-sm whitespace-normal ${n.is_read ? "text-slate-400" : "text-slate-100"} hover:bg-slate-800`}
                onClick={() => {
                  setOpen(false);
                  if (!n.is_read) void markRead(n.id);
                }}
              >
                <p className="font-medium">{n.title}</p>
                <p className="mt-0.5 text-xs text-slate-500 line-clamp-2">{n.message}</p>
                <p className="mt-1 text-xs font-medium text-brand-500">View Payment</p>
              </Link>
            ))}
          </div>
        </div>
      ) : null}
    </div>
  );
}
