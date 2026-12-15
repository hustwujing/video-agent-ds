const form = document.querySelector("#login");
const submit = document.querySelector("#auth-submit");
const toggle = document.querySelector("#auth-toggle");
const error = form.querySelector(".error");
let registering = false;
error.textContent = AuthNotice.message();

toggle.onclick = () => {
  registering = !registering;
  submit.textContent = registering ? "注册并登录" : "登录";
  toggle.textContent = registering ? "已有账号，返回登录" : "注册账号";
  form.elements.username.minLength = registering ? 3 : 1;
  form.elements.password.minLength = registering ? 12 : 1;
  form.elements.password.autocomplete = registering ? "new-password" : "current-password";
  form.elements.password.value = "";
  document.querySelector("#auth-hint").hidden = !registering;
  error.textContent = "";
  form.elements.username.focus();
};
form.onsubmit = async (event) => {
  event.preventDefault();
  const fields = Object.fromEntries(new FormData(form));
  submit.disabled = toggle.disabled = true;
  error.textContent = "";
  try {
    const res = await request(registering ? "./api/register" : "./api/login", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(fields),
    });
    if (!res.ok) throw await responseError(res, {redirectUnauthorized: false});
    const target = new URL("./", location.href);
    const cid = new URLSearchParams(location.search).get("conversation");
    if (cid) target.searchParams.set("conversation", cid);
    location.replace(target);
  } catch (failure) {
    error.textContent = failure.message;
    submit.disabled = toggle.disabled = false;
  }
};
