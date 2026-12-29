import { look, street } from "./street.js";

const config = JSON.parse(document.querySelector('meta[name="config"]').content);
// Read before the client starts, because it clears what an emailed link put in the address.
const link = new URLSearchParams(location.hash.slice(1));
const db = window.supabase.createClient(config.supabaseUrl, config.supabaseKey);
const authorizationId = new URLSearchParams(location.search).get("authorization_id");

const $ = (id) => document.getElementById(id);
const VIEWS = ["loading", "signup", "signin", "forgot", "sent", "reset", "consent", "account", "remove"];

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

/** Write a phone number the way people read it: (602) 555-0100. */
function formatPhone(input) {
  const digits = input.replace(/\D/g, "").replace(/^1/, "").slice(0, 10);
  if (digits.length < 4) return digits;
  const local = digits.length < 7 ? digits.slice(3) : `${digits.slice(3, 6)}-${digits.slice(6)}`;
  return `(${digits.slice(0, 3)}) ${local}`;
}

/** What is wrong with a field, in words that say how to fix it. */
function mistake({ name, value, validity, minLength }) {
  if (!value.trim()) {
    return {
      full_name: "Enter your name.",
      phone: "Enter your mobile number.",
      email: "Enter your email.",
      password: "Enter a password.",
    }[name];
  }
  if (name === "email" && validity.typeMismatch) return "Enter an email like name@example.com.";
  if (name === "password" && value.length < minLength) {
    return `Use at least ${minLength} characters.`;
  }
  if (name === "phone") {
    try {
      toE164(value);
    } catch (error) {
      return error.message;
    }
  }
  return "";
}

/** Show a field's mistake under it, or its hint when there is none. */
function check(input) {
  const wrong = mistake(input);
  const note = $(`${input.id}-note`);
  note.textContent = wrong || note.dataset.hint;
  note.classList.toggle("wrong", Boolean(wrong));
  note.classList.toggle("done", !wrong);
  input.setAttribute("aria-invalid", Boolean(wrong));
  return !wrong;
}

/** Check every field, and move to the first one that needs fixing. */
function ready(form) {
  const inputs = [...form.querySelectorAll("input:enabled")];
  const wrong = inputs.filter((input) => !check(input));
  wrong[0]?.focus();
  return !wrong.length;
}

/** Watch the field in use. Shops close their shutters for passwords, and one peeks at a shown one. */
function watch() {
  const field = document.activeElement.closest(".field");
  const password = field?.querySelector(".password input");
  street.classList.toggle("shy", Boolean(password));
  street.classList.toggle("peek", password?.type === "text");
  if (!field) return;
  const box = field.getBoundingClientRect();
  look(box.left + box.width / 4, box.top + box.height / 2);
}

function hidePasswords() {
  for (const button of document.querySelectorAll(".reveal")) reveal(button, false);
}

function reveal(button, shown) {
  button.previousElementSibling.type = shown ? "text" : "password";
  button.textContent = shown ? "Hide" : "Show";
  button.setAttribute("aria-label", `${button.textContent} password`);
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
  if (!user && location.hash === "#signin") return show("signin");
  if (!user) return showSignup({ needsCredentials: true });

  const profile = unwrap(
    await db.from("profiles").select("id").eq("id", user.id).maybeSingle(),
  );
  if (!profile) return showSignup({ needsCredentials: false });

  if (authorizationId) return showConsent();
  $("mcp-url").textContent = config.mcpUrl;
  show("account");
  street.classList.add("cheer");
}

/** Open the page an emailed reset link leads to, or say why the link did not work. */
async function openLink() {
  if (link.get("type") === "recovery" && (await currentUser())) return show("reset");
  if (!link.has("error_code")) return advance();
  show("forgot");
  report("That link has expired or was already used. Send yourself a new one.");
}

function showSignup({ needsCredentials }) {
  $("credentials").hidden = !needsCredentials;
  $("credentials").disabled = !needsCredentials;
  $("signin-switch").hidden = !needsCredentials;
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
  if (!ready(event.target)) return;
  hidePasswords();
  const form = Object.fromEntries(new FormData(event.target));
  attempt($("signup-submit"), async () => {
    const phone = toE164(form.phone);
    let user = await currentUser();
    if (!user) {
      const signup = await db.auth.signUp({ email: form.email, password: form.password });
      if (signup.error?.code === "user_already_exists") {
        throw new Error("That email already has an account. Sign in instead.");
      }
      const created = unwrap(signup);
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
  if (!ready(event.target)) return;
  hidePasswords();
  const form = Object.fromEntries(new FormData(event.target));
  attempt(event.submitter, async () => {
    unwrap(await db.auth.signInWithPassword(form));
    await advance();
  });
});

$("forgot").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!ready(event.target)) return;
  const { email } = Object.fromEntries(new FormData(event.target));
  attempt(event.submitter, async () => {
    // Come back to this same page, so that connecting Claude can continue.
    const redirectTo = location.origin + location.pathname + location.search;
    const { error } = await db.auth.resetPasswordForEmail(email, { redirectTo });
    if (error?.code === "email_address_not_authorized") {
      throw new Error("Password reset emails are not available yet.");
    }
    if (error?.code === "over_email_send_rate_limit") {
      throw new Error("Too many reset emails were sent. Try again in an hour.");
    }
    if (error) throw error;
    $("sent-to").textContent = email;
    show("sent");
  });
});

$("reset").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!ready(event.target)) return;
  hidePasswords();
  const { password } = Object.fromEntries(new FormData(event.target));
  attempt(event.submitter, async () => {
    const { error } = await db.auth.updateUser({ password });
    // Typing the old password is fine: it is still the one they want.
    if (error && error.code !== "same_password") throw error;
    event.target.reset();
    await advance();
  });
});

$("remove").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!ready(event.target)) return;
  hidePasswords();
  const { password } = Object.fromEntries(new FormData(event.target));
  attempt(event.submitter, async () => {
    const user = await currentUser();
    if (!user) return advance();
    const signin = await db.auth.signInWithPassword({ email: user.email, password });
    if (signin.error?.code === "invalid_credentials") {
      throw new Error("That is not your password. Your account was not deleted.");
    }
    const { session } = unwrap(signin);
    const response = await fetch("/account/delete", {
      method: "POST",
      headers: { Authorization: `Bearer ${session.access_token}` },
    });
    if (!response.ok) {
      const { detail } = await response.json().catch(() => ({}));
      throw new Error(detail ?? "Your account was not deleted. Try again.");
    }
    await db.auth.signOut({ scope: "local" });
    location.assign("/#deleted");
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

$("signup").elements.phone.addEventListener("input", ({ target }) => {
  // Leave the text alone while someone edits the middle of it, so the cursor stays put.
  if (target.selectionStart === target.value.length) target.value = formatPhone(target.value);
});

for (const input of document.querySelectorAll("form input")) {
  // Wait until someone leaves a field to call it wrong, then clear the mistake as they fix it.
  input.addEventListener("blur", () => input.value && check(input));
  input.addEventListener("input", () => {
    if (input.getAttribute("aria-invalid") === "true" || !mistake(input)) check(input);
  });
}

for (const button of document.querySelectorAll(".reveal")) {
  button.addEventListener("click", () => {
    reveal(button, button.previousElementSibling.type === "password");
    watch();
  });
}

document.addEventListener("focusin", watch);
document.addEventListener("focusout", () => requestAnimationFrame(watch));
document.addEventListener("pointermove", ({ clientX, clientY }) => {
  if (!document.activeElement.closest(".field")) look(clientX, clientY);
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

for (const button of document.querySelectorAll("[data-show]")) {
  button.addEventListener("click", () => {
    hidePasswords();
    show(button.dataset.show);
  });
}
$("to-forgot").addEventListener("click", () => {
  $("forgot-email").value = $("signin-email").value;
});
$("to-signup").addEventListener("click", () => showSignup({ needsCredentials: true }));

try {
  const metros = unwrap(await db.from("metros").select("slug,name").order("name"));
  $("signup").elements.metro_slug.append(...metros.map(({ slug, name }) => new Option(name, slug)));
  await openLink();
} catch (error) {
  report(error.message);
}
