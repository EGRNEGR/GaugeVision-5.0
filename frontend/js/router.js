import { getSession } from "./api.js";

const ROUTES = ["/login", "/operator", "/supervisor"];

export function normalizeRoute(raw) {
  const cleaned = String(raw || "")
    .replace(/^#/, "")
    .split("?")[0]
    .replace(/\/+$/, "") || "/login";
  return ROUTES.includes(cleaned) ? cleaned : "/login";
}

export function currentRoute() {
  if (location.hash && location.hash.startsWith("#/")) {
    return normalizeRoute(location.hash);
  }
  const path = location.pathname;
  if (ROUTES.includes(path)) {
    return path;
  }
  return "/login";
}

export function defaultRouteForRole(role) {
  if (role === "operator") return "/operator";
  if (role === "supervisor" || role === "admin") return "/supervisor";
  return "/login";
}

export function resolveGuardedRoute(targetRoute) {
  const session = getSession();
  if (!session) {
    return "/login";
  }
  const route = normalizeRoute(targetRoute);
  if (route === "/login") {
    return defaultRouteForRole(session.role);
  }
  if (session.role === "operator" && route === "/supervisor") {
    return "/operator";
  }
  return route;
}

export function navigateTo(route) {
  const guarded = resolveGuardedRoute(route);
  const targetHash = `#${guarded}`;
  if (location.hash !== targetHash) {
    location.hash = targetHash;
  } else {
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  }
  return guarded;
}
