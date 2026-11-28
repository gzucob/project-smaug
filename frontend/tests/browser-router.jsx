export function useRouter() {
  return router;
}

export function usePathname() {
  return location.pathname;
}

const router = {
  push(path) { document.documentElement.dataset.pushed = path; },
  refresh() {
    const data = document.documentElement.dataset;
    data.refreshes = String(Number(data.refreshes ?? 0) + 1);
    window.dispatchEvent(new Event("smaug:refresh"));
  },
};

export default function Link(properties) {
  return <a {...properties} />;
}
