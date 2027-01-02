// Placeholder page: shows who is signed in, until the console application replaces it.
(async () => {
  const status = document.getElementById("status");
  const signIn = document.getElementById("sign-in");
  const signOut = document.getElementById("sign-out");
  const headers = { "X-Console-Request": "1" };
  const reasons = {
    no_role: "Your account has no console role. Ask for the operator or team-lead role.",
    expired: "The sign-in took too long or was started in another tab. Try again.",
    refused: "The sign-in was cancelled.",
    failed: "The sign-in failed. The gateway log says why.",
    unavailable: "The sign-in service did not answer. Try again shortly.",
  };

  signIn.addEventListener("click", () => location.assign("/console/api/auth/login"));
  signOut.addEventListener("click", async () => {
    const response = await fetch("/console/api/auth/logout", { method: "POST", headers });
    if (response.ok) location.assign("/console/");
    else status.textContent = "Sign-out failed. Try again.";
  });

  const response = await fetch("/console/api/session", { headers });
  if (response.status === 404) return; // sign-in is not set up on this gateway
  if (response.ok) {
    const me = await response.json();
    const role = me.role === "operator" ? "operator" : `team lead: ${me.teams.join(", ") || "no team"}`;
    status.textContent = `Signed in as ${me.name} (${role}).`;
    signOut.hidden = false;
    return;
  }
  const reason = new URLSearchParams(location.search).get("signin");
  if (response.status === 401) {
    status.textContent = Object.hasOwn(reasons, reason) ? reasons[reason] : "You are not signed in.";
    signIn.hidden = false;
  } else {
    status.textContent = reasons.unavailable;
  }
})();
