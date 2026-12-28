const config = JSON.parse(document.querySelector('meta[name="config"]').content);
const db = window.supabase.createClient(config.supabaseUrl, config.supabaseKey);
const authorizationId = new URLSearchParams(location.search).get("authorization_id");

const $ = (id) => document.getElementById(id);
const VIEWS = ["loading", "signup", "signin", "consent", "account"];

function show(view) {
  for (const id of VIEWS) $(id).hidden = id !== view;
  $("problem").hidden = true;
}

function report(message) {
  $("loading").hidden = true;
  $("problem").textContent = message;
  $("problem").hidden = false;
  $("problem").scrollIntoView({ block: "nearest" });
}

/** Run an action once per click, and show its error next to the form. */
async function attempt(button, action) {
  button.disabled = true;
  $("problem").hidden = true;
  try {
    await action();
  } catch (error) {
    report(error.message);
  } finally {
    button.disabled = false;
  }
}

/** Unwrap a Supabase result, which reports errors instead of throwing them. */
function unwrap({ data, error }) {
  if (error) throw error;
  return data;
}

function toE164(input) {
  const digits = input.replace(/\D/g, "").replace(/^1(?=\d{10}$)/, "");
  if (!/^[2-9]\d{9}$/.test(digits)) throw new Error("Enter a 10 digit US mobile number.");
  return `+1${digits}`;
}

/** Turn the dial to each digit typed, the way a rotary phone would. */
function dial(digit) {
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const degrees = 30 + 30 * (Number(digit) || 10);
  $("dial-plate").animate(
    [
      { transform: "rotate(0)", easing: "ease-out" },
      { transform: `rotate(${degrees}deg)`, offset: 0.4, easing: "linear" },
      { transform: "rotate(0)" },
    ],
    { duration: 250 + degrees * 2 },
  );
}

async function currentUser() {
  const { session } = unwrap(await db.auth.getSession());
  if (!session) return null;
  // The stored session can outlive the account, so confirm it with the server.
  const { data, error } = await db.auth.getUser();
  if (!error) return data.user;
  if (error.status !== 401 && error.status !== 403) throw error;
  await db.auth.signOut({ scope: "local" });
  return null;
}

/** Decide what the person needs next: an account, a profile, approval, or nothing. */
async function advance() {
  const user = await currentUser();
  if (!user) return showSignup({ needsCredentials: true });

  const profile = unwrap(
    await db.from("profiles").select("id").eq("id", user.id).maybeSingle(),
  );
  if (!profile) return showSignup({ needsCredentials: false });

  if (authorizationId) return showConsent();
  $("mcp-url").textContent = config.mcpUrl;
  show("account");
}

function showSignup({ needsCredentials }) {
  $("credentials").hidden = !needsCredentials;
  $("credentials").disabled = !needsCredentials;
  $("to-signin").hidden = !needsCredentials;
  $("signup-title").textContent = needsCredentials ? "Create your account" : "Finish your account";
  $("signup-submit").textContent = needsCredentials ? "Create account" : "Save and continue";
  show("signup");
}

async function showConsent() {
  const details = unwrap(await db.auth.oauth.getAuthorizationDetails(authorizationId));
  // Already approved earlier, so there is nothing left to ask.
  if (!details.authorization_id) return leave(details.redirect_url);
  $("client-name").textContent = details.client.name;
  $("client-host").textContent = new URL(details.redirect_uri).host;
  show("consent");
}

function leave(url) {
  show("loading");
  location.assign(url);
}

$("signup").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = Object.fromEntries(new FormData(event.target));
  attempt($("signup-submit"), async () => {
    const phone = toE164(form.phone);
    let user = await currentUser();
    if (!user) {
      const created = unwrap(await db.auth.signUp({ email: form.email, password: form.password }));
      if (!created.session) {
        throw new Error("Check your email to confirm the account, then come back and sign in.");
      }
      user = created.user;
    }
    unwrap(
      await db.from("profiles").insert({
        id: user.id,
        full_name: form.full_name.trim(),
        phone,
        metro_slug: form.metro_slug,
      }),
    );
    await advance();
  });
});

$("signin").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = Object.fromEntries(new FormData(event.target));
  attempt(event.submitter, async () => {
    unwrap(await db.auth.signInWithPassword(form));
    await advance();
  });
});

$("approve").addEventListener("click", ({ currentTarget }) =>
  attempt(currentTarget, async () => {
    const options = { skipBrowserRedirect: true };
    leave(unwrap(await db.auth.oauth.approveAuthorization(authorizationId, options)).redirect_url);
  }),
);

$("deny").addEventListener("click", ({ currentTarget }) =>
  attempt(currentTarget, async () => {
    const options = { skipBrowserRedirect: true };
    leave(unwrap(await db.auth.oauth.denyAuthorization(authorizationId, options)).redirect_url);
  }),
);

$("signup").elements.phone.addEventListener("input", ({ data }) => {
  if (/^\d$/.test(data)) dial(data);
});

$("copy").addEventListener("click", ({ currentTarget }) =>
  attempt(currentTarget, async () => {
    await navigator.clipboard.writeText(config.mcpUrl);
    currentTarget.textContent = "Copied";
  }),
);

$("signout").addEventListener("click", ({ currentTarget }) =>
  attempt(currentTarget, async () => {
    unwrap(await db.auth.signOut({ scope: "local" }));
    await advance();
  }),
);

$("to-signin").addEventListener("click", () => show("signin"));
$("to-signup").addEventListener("click", () => showSignup({ needsCredentials: true }));

try {
  const metros = unwrap(await db.from("metros").select("slug,name").order("name"));
  $("signup").elements.metro_slug.append(...metros.map(({ slug, name }) => new Option(name, slug)));
  await advance();
} catch (error) {
  report(error.message);
}
