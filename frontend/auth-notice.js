// Only fixed public reasons cross the login redirect; never copy response text or credentials.
window.AuthNotice = (() => {
  const messages = Object.freeze({
    session_missing: "未携带登录凭证，请先登录",
    session_invalid: "登录凭证格式异常，请重新登录",
    session_expired: "登录已过期，请重新登录",
    session_revoked: "登录凭证已撤销，请重新登录",
    session_not_found: "登录凭证已失效，请重新登录",
    not_authenticated: "需要登录后继续操作",
  });
  const known = code => Object.hasOwn(messages, code) ? code : "not_authenticated";
  const reference = value => /^[0-9a-f]{32}$/.test(value || "") ? value : "";
  return {
    redirect(failure = {}) {
      const url = new URL("./login.html", location.href);
      const id = new URLSearchParams(location.search).get("conversation");
      if (id) url.searchParams.set("conversation", id);
      url.searchParams.set("reason", known(failure.code));
      const ref = reference(failure.reference);
      if (ref) url.searchParams.set("reference", ref);
      location.replace(url);
    },
    message() {
      const params = new URLSearchParams(location.search);
      if (!params.has("reason")) return "";
      const ref = reference(params.get("reference"));
      return messages[known(params.get("reason"))] + (ref ? " · 排查编号 " + ref : "");
    },
  };
})();
