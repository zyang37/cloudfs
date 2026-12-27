/* Shows the newest release beside the GitHub icon in the header. The theme shows only the
   "latest" release, which on GitHub leaves out pre-releases. */
(async () => {
  const link = document.querySelector(".cfs-source");
  const label = link?.querySelector(".cfs-version");
  if (!label) return;
  const key = "cfs-version";
  try {
    let version = sessionStorage.getItem(key);
    if (!version) {
      const repo = new URL(link.href).pathname;
      const response = await fetch(`https://api.github.com/repos${repo}/releases?per_page=1`);
      if (!response.ok) return;
      version = (await response.json())[0]?.tag_name;
      if (!version) return;
      sessionStorage.setItem(key, version);
    }
    label.textContent = version;
    label.hidden = false;
  } catch {
    /* Offline or blocked: the icon still links to the repository. */
  }
})();
