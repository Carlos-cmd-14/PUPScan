const app = document.querySelector("#app");
let csrf = "";
let currentUser = null;
let page = "Dashboard";
let dashboardData = null;
let scanner = null;
const externalScriptLoads = new Map();
const YEAR_LEVELS = ["1st Year", "2nd Year", "3rd Year", "4th Year", "5th Year", "Other"];
const SUBJECT_INITIAL_IGNORED_WORDS = new Set(["a", "an", "and", "for", "in", "of", "on", "the", "to"]);

function loadExternalScript(url, globalName) {
  if (typeof window[globalName] === "function") return Promise.resolve();
  if (!externalScriptLoads.has(url)) {
    const loading = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      const timeout = setTimeout(() => {
        script.remove();
        reject(new Error("Timed out loading this feature. Check your internet connection and try again."));
      }, 15000);
      script.async = true;
      script.src = url;
      script.onload = () => {
        clearTimeout(timeout);
        if (typeof window[globalName] === "function") resolve();
        else reject(new Error("This feature could not be initialized. Try again."));
      };
      script.onerror = () => {
        clearTimeout(timeout);
        reject(new Error("Could not load this feature. Check your internet connection and try again."));
      };
      document.head.appendChild(script);
    }).catch(error => {
      externalScriptLoads.delete(url);
      throw error;
    });
    externalScriptLoads.set(url, loading);
  }
  return externalScriptLoads.get(url);
}

async function api(path, options = {}) {
  const opts = { ...options, headers: { "Content-Type": "application/json", "X-CSRFToken": csrf, ...(options.headers || {}) } };
  if (opts.method === "GET") delete opts.headers["Content-Type"];
  const response = await fetch(path, opts);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "Request failed");
  return data;
}

function toast(message) {
  const el = document.querySelector("#toast");
  el.textContent = message;
  el.classList.remove("hidden");
  clearTimeout(window.toastTimer);
  window.toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
}

function esc(value) {
  const div = document.createElement("div");
  div.textContent = value == null ? "" : String(value);
  return div.innerHTML;
}

function bindPasswordToggles() {
  document.querySelectorAll("[data-password-toggle]").forEach(toggle => {
    const input = document.getElementById(toggle.dataset.passwordToggle);
    if (!input) throw new Error("Password toggle field was not found");
    toggle.onclick = () => {
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      toggle.textContent = show ? "Hide" : "Show";
      toggle.setAttribute("aria-label", show ? "Hide password" : "Show password");
      toggle.setAttribute("aria-pressed", String(show));
    };
  });
}

async function init() {
  const csrfData = await fetch("/api/csrf").then(r => r.json());
  csrf = csrfData.token;
  const session = await api("/api/session", { method: "GET" });
  if (!session.authenticated) {
    renderLogin();
  } else {
    currentUser = session.user;
    renderShell();
  }
}

function renderLogin() {
  app.innerHTML = `<main class="login-page">
    <section class="login-card">
      <div class="login-brand"><img src="/image.png" alt="PUPScan"><div><strong>PUPScan</strong><span>PUP - Quezon City Campus</span></div></div>
      <h1>Welcome back</h1><p>Sign in to the attendance system</p>
      <form id="loginForm">
        <label>Username or student ID<input name="username" autocomplete="username" required></label>
        <div class="password-group"><label for="loginPassword">Password</label><div class="password-field">
          <input id="loginPassword" name="password" type="password" autocomplete="current-password" required>
          <button class="password-toggle" type="button" data-password-toggle="loginPassword" aria-controls="loginPassword" aria-label="Show password" aria-pressed="false">Show</button>
        </div></div>
        <button class="primary" type="submit">Sign in</button>
      </form>
      <p class="signup-prompt">New student or instructor? <button id="signupButton" class="text-button" type="button">Create an account</button></p>
    </section>
  </main>`;
  bindPasswordToggles();
  document.querySelector("#signupButton").onclick = renderSignup;
  document.querySelector("#loginForm").addEventListener("submit", async event => {
    event.preventDefault();
    const d = new FormData(event.currentTarget);
    try {
      const data = await api("/api/login", { method: "POST", body: JSON.stringify({ username: d.get("username"), password: d.get("password") }) });
      currentUser = data.user;
      page = "Dashboard";
      renderShell();
    } catch (error) {
      toast(error.message);
    }
  });
}

function renderSignup() {
  app.innerHTML = `<main class="login-page">
    <section class="login-card">
      <div class="login-brand"><img src="/image.png" alt="PUPScan"><div><strong>PUPScan</strong><span>PUP - Quezon City Campus</span></div></div>
      <h1>Create your account</h1><p>Sign up as a student or instructor</p>
      <form id="signupForm">
        <label>Account type<select name="role" id="signupRole" required><option value="Student">Student</option><option value="Instructor">Instructor</option></select></label>
        <label>Full name<input name="name" autocomplete="name" maxlength="120" required></label>
        <label>Username<input name="username" autocomplete="username" minlength="3" maxlength="80" required></label>
        <label>Email<input name="email" type="email" autocomplete="email" placeholder="name@example.com" maxlength="120" required></label>
        <label id="studentIdField">Student ID<input name="student_id" id="signupStudentId" maxlength="30" required></label>
        <div class="password-group"><label for="signupPassword">Password</label><div class="password-field">
          <input id="signupPassword" name="password" type="password" autocomplete="new-password" minlength="8" maxlength="128" required>
          <button class="password-toggle" type="button" data-password-toggle="signupPassword" aria-controls="signupPassword" aria-label="Show password" aria-pressed="false">Show</button>
        </div></div>
        <div class="password-group"><label for="signupConfirmPassword">Confirm password</label><div class="password-field">
          <input id="signupConfirmPassword" name="confirm_password" type="password" autocomplete="new-password" minlength="8" maxlength="128" required>
          <button class="password-toggle" type="button" data-password-toggle="signupConfirmPassword" aria-controls="signupConfirmPassword" aria-label="Show password" aria-pressed="false">Show</button>
        </div></div>
        <button class="primary" type="submit">Create account</button>
      </form>
      <p class="signup-prompt">Already registered? <button id="backToLogin" class="text-button" type="button">Sign in</button></p>
      <p class="auth-note">Administrator accounts cannot be created through public sign-up.</p>
    </section>
  </main>`;
  bindPasswordToggles();
  const roleSelect=document.querySelector("#signupRole");
  const studentId=document.querySelector("#signupStudentId");
  roleSelect.addEventListener("change",()=>{
    const isStudent=roleSelect.value==="Student";
    document.querySelector("#studentIdField").classList.toggle("hidden",!isStudent);
    studentId.required=isStudent;
  });
  document.querySelector("#backToLogin").onclick=renderLogin;
  document.querySelector("#signupForm").addEventListener("submit",async event=>{
    event.preventDefault();
    const data=Object.fromEntries(new FormData(event.currentTarget));
    if(data.password!==data.confirm_password){
      toast("Passwords do not match");
      return;
    }
    delete data.confirm_password;
    try {
      const result=await api("/api/signup",{method:"POST",body:JSON.stringify(data)});
      currentUser=result.user;
      page="Dashboard";
      renderShell();
      toast("Account created. Welcome to PUPScan.");
    } catch(error) {
      toast(error.message);
    }
  });
}

const navByRole = {
  Administrator: ["Dashboard", "Students", "Instructors", "Classes", "Monitoring", "Reports", "Activity Log"],
  Instructor: ["Dashboard", "My Classes", "Attendance Sessions", "Live Attendance", "Reports", "Feedback", "Activity Log"],
  Student: ["Dashboard", "Scan Attendance", "My Attendance", "My Classes", "Feedback", "Notifications", "Activity Log"]
};

function renderShell() {
  const nav = navByRole[currentUser.role].map(name =>
    `<button class="nav-item ${page === name ? "active" : ""}" data-page="${esc(name)}"><span>${navIcon(name)}</span>${esc(name)}</button>`
  ).join("");
  app.innerHTML = `<div class="app-shell">
    <aside class="sidebar"><div class="sidebar-brand"><img src="/image.png" alt=""><div><strong>PUPScan</strong><small>Quezon City Campus</small></div></div><nav>${nav}</nav></aside>
    <div class="workspace">
      <header class="topbar"><button id="menuButton" class="menu-button" aria-label="Open menu" aria-expanded="false">☰</button><div class="topbar-title">${esc(page)}</div>${currentUser.role !== "Student" ? '<a class="export-link" href="/api/reports/csv">Export CSV</a>' : ""}<div class="user-menu"><div class="avatar">${esc(initials(currentUser.name))}</div><div><strong>${esc(currentUser.name)}</strong><small>${esc(currentUser.role)}</small></div><button id="logoutButton">Logout</button></div></header>
      <main id="mainContent" class="main-content"></main>
    </div>
  </div>`;
  document.querySelectorAll("[data-page]").forEach(button => button.addEventListener("click", () => navigate(button.dataset.page)));
  document.querySelector("#logoutButton").onclick = async () => {
    await api("/api/logout", { method: "POST", body: "{}" });
    currentUser = null;
    renderLogin();
  };
  document.querySelector("#menuButton").onclick = event => {
    const button = event.currentTarget;
    const isOpen = document.querySelector(".sidebar").classList.toggle("open");
    button.textContent = isOpen ? "×" : "☰";
    button.setAttribute("aria-label", isOpen ? "Close menu" : "Open menu");
    button.setAttribute("aria-expanded", String(isOpen));
  };
  navigate(page);
}

function navIcon(name) {
  return ({Dashboard:"◫", Students:"♙", Instructors:"♙", Classes:"▤", Reports:"▥", "Activity Log":"◷",
    "My Classes":"▤", "Attendance Sessions":"◉", "Live Attendance":"▦", Feedback:"☆",
    "Scan Attendance":"▦", "My Attendance":"☷", Notifications:"!"}[name] || "•");
}
function initials(name) {
  return name.split(/\s+/).map(x => x[0]).slice(0, 2).join("").toUpperCase();
}
function subjectInitials(name) {
  const words = String(name || "").match(/[A-Za-z0-9]+/g) || [];
  const trailingNumbers = [];
  while (words.length && /^\d+$/.test(words[words.length - 1])) {
    trailingNumbers.unshift(words.pop());
  }
  const acronym = words
    .filter(word => !SUBJECT_INITIAL_IGNORED_WORDS.has(word.toLowerCase()))
    .map(word => word[0])
    .join("")
    .toUpperCase();
  return [acronym, ...trailingNumbers].filter(Boolean).join(" ") || String(name || "");
}
function navigate(name) {
  page = name;
  if (scanner) { scanner.clear().catch(() => {}); scanner = null; }
  if (document.querySelector(".sidebar")) {
    document.querySelectorAll(".nav-item").forEach(n => n.classList.toggle("active", n.dataset.page === name));
    document.querySelector(".topbar-title").textContent = name;
  }
  const main = document.querySelector("#mainContent");
  if (!main) return;
  main.innerHTML = `<div class="loading">Loading…</div>`;
  if (name === "Dashboard") renderDashboard(main);
  else if (name === "Students" || name === "Instructors") renderUsers(main, name === "Students" ? "Student" : "Instructor");
  else if (name === "Classes" || name === "My Classes") renderClasses(main);
  else if (name === "Monitoring" && currentUser.role === "Administrator") renderAdminMonitoring(main);
  else if (name === "Attendance Sessions") renderSessions(main);
  else if (name === "Live Attendance") renderSessions(main, true);
  else if (name === "Scan Attendance") renderScanner(main);
  else if (name === "My Attendance") renderMyAttendance(main);
  else if (name === "Reports") renderReports(main);
  else if (name === "Activity Log") renderActivityLog(main);
  else if (name === "Feedback") renderFeedback(main);
  else if (name === "Notifications") renderNotifications(main);
  else main.innerHTML = `<section class="panel"><h2>${esc(name)}</h2><p class="muted">No recent activity.</p></section>`;
  document.querySelector(".sidebar")?.classList.remove("open");
  const menuButton=document.querySelector("#menuButton");
  if(menuButton){
    menuButton.textContent="☰";
    menuButton.setAttribute("aria-label","Open menu");
    menuButton.setAttribute("aria-expanded","false");
  }
}

async function renderDashboard(main) {
  dashboardData = await api("/api/dashboard", { method: "GET" });
  if (currentUser.role === "Administrator") {
    main.innerHTML = `<div class="stats-grid">
      ${stat("Total students", dashboardData.students)}${stat("Instructors", dashboardData.instructors)}
      ${stat("Classes", dashboardData.classes)}${stat("Sessions", dashboardData.sessions)}
      </div><section class="panel"><div class="panel-head"><h2>Recent system activity</h2><button class="secondary" data-go="Activity Log">View all</button></div>
      ${dashboardData.activity.length ? `<div class="activity-list">${dashboardData.activity.map(x =>
        `<div class="activity-row"><span>◷</span><div><strong>${esc(x.action.replaceAll("_"," "))}</strong><small>${esc(x.details)} · ${esc(new Date(x.time).toLocaleString())}</small></div></div>`).join("")}</div>` :
        `<p class="muted">No activity yet.</p>`}</section>`;
  } else if (currentUser.role === "Instructor") {
    main.innerHTML = `<div class="stats-grid">${stat("Assigned classes", dashboardData.classes.length)}
      ${stat("Active sessions", dashboardData.active_sessions)}
      ${stat("Enrolled students", dashboardData.classes.reduce((n,c)=>n+c.students,0))}
      ${stat("Recent records", dashboardData.recent.length)}</div>
      <section class="panel"><div class="panel-head"><h2>Assigned classes</h2><button class="secondary" data-go="My Classes">View all</button></div>
      ${dashboardData.classes.length ? dashboardData.classes.map(c => `<div class="class-row"><div class="class-icon">${esc(subjectInitials(c.name))}</div><div class="class-info"><strong>${esc(c.name)}</strong><small>${esc(c.code)} · ${esc(c.section)} · ${esc(c.year_level)} · ${esc(c.schedule)} · ${c.students} students</small></div></div>`).join("") : `<p class="muted">No classes assigned.</p>`}</section>
      <section class="panel"><h2>Recent attendance</h2>${table(["Student","Class","Status","Time"], dashboardData.recent.map(r => [r.student,r.class,r.status,new Date(r.time).toLocaleString()]))}</section>`;
  } else {
    main.innerHTML = `<div class="stats-grid">${stat("Attendance", dashboardData.percentage+"%")}
      ${stat("Present", dashboardData.present)}${stat("Late", dashboardData.late)}${stat("Absent", dashboardData.absent)}</div>
      <div class="dashboard-grid"><section class="panel"><h2>Enrolled subjects</h2>${dashboardData.classes.length ? dashboardData.classes.map(c =>
        `<div class="class-row"><div class="class-icon">${esc(subjectInitials(c.name))}</div><div class="class-info"><strong>${esc(c.name)}</strong><small>${esc(c.section)} · ${esc(c.year_level)} · ${esc(c.schedule)} · ${esc(c.instructor)}</small></div></div>`).join("") : `<p class="muted">No enrolled classes.</p>`}</section>
      <section class="panel"><h2>Recent attendance</h2>${table(["Class","Status","Recorded"], dashboardData.records.map(r => [r.class,r.status,new Date(r.time).toLocaleString()]))}</section></div>`;
  }
  main.querySelectorAll("[data-go]").forEach(b => b.onclick = () => navigate(b.dataset.go));
}

async function renderActivityLog(main, pageNumber=1) {
  const data=await api(`/api/activity?page=${pageNumber}`,{method:"GET"});
  const scopeDescription=currentUser.role==="Administrator"
    ?"All recorded system events."
    :currentUser.role==="Instructor"
      ?"Your actions and activity in classes assigned to you."
      :"Your actions and events directly involving your account or attendance.";
  const rows=data.items.map(item=>`<tr><td>${esc(item.actor)}<small class="table-subtext">${esc(item.actor_role)}</small></td>
    <td>${esc(item.action.replaceAll("_"," "))}</td><td>${esc(item.details||"No details")}</td>
    <td>${esc(new Date(item.time).toLocaleString())}</td></tr>`).join("");
  main.innerHTML=`<section class="panel"><div class="panel-head"><h2>Activity log</h2><span class="chip">${data.total} events</span></div>
    <p class="muted">${scopeDescription} Events are shown newest first.</p>
    ${rows?`<div class="table-wrap"><table><thead><tr><th>Actor</th><th>Activity</th><th>Details</th><th>Time</th></tr></thead><tbody>${rows}</tbody></table></div>`:`<p class="muted">No activity is available for your role yet.</p>`}
    <div class="form-actions"><button id="previousActivity" class="secondary" ${pageNumber<=1?"disabled":""}>Previous</button>
    <span class="muted">Page ${data.page}</span><button id="nextActivity" class="secondary" ${data.has_more?"":"disabled"}>Next</button></div></section>`;
  document.querySelector("#previousActivity").onclick=()=>renderActivityLog(main,pageNumber-1);
  document.querySelector("#nextActivity").onclick=()=>renderActivityLog(main,pageNumber+1);
}
function stat(label, value) {
  return `<article class="stat-card"><span>${esc(label)}</span><strong>${esc(value)}</strong></article>`;
}
function table(headers, rows) {
  if (!rows.length) return `<p class="muted">No records available.</p>`;
  return `<div class="table-wrap"><table><thead><tr>${headers.map(h=>`<th>${esc(h)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(row=>`<tr>${row.map((v,i)=>`<td>${i===2 && ["Present","Late","Absent"].includes(v) ? statusChip(v) : esc(v)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}
function statusChip(status) { return `<span class="chip ${status.toLowerCase()=="present"?"green":status.toLowerCase()=="late"?"amber":"red"}">${esc(status)}</span>`; }
function attendanceStatusChip(status) {
  const tone = status === "Present" ? "green" : status === "Late" || status === "Pending review" ? "amber" : "red";
  return `<span class="chip ${tone}">${esc(status)}</span>`;
}
function liveRecordsMarkup(records) {
  if (!records.length) return `<p class="muted">No records available.</p>`;
  const resultLabels = { verified: "Within campus", outside: "Outside campus", uncertain: "Borderline", unavailable: "Unavailable" };
  return `<div class="table-wrap"><table><thead><tr><th>Student</th><th>Status</th><th>Location</th><th>Distance / accuracy</th><th>Recorded</th><th>Instructor decision</th></tr></thead><tbody>
    ${records.map(r => {
      const location = r.location;
      const distance = location && location.distance_meters != null
        ? `${location.distance_meters} m / ±${location.accuracy_meters} m` : "Not available";
      const actions = r.status === "Pending review"
        ? `<div class="session-actions"><button class="primary" data-review="allow" data-record="${r.id}">Allow</button><button class="danger" data-review="deny" data-record="${r.id}">Deny</button></div>`
        : location && location.decision ? esc(location.decision === "allow" ? "Allowed" : "Denied") : "Not reviewed";
      return `<tr><td>${esc(r.student)}</td><td>${attendanceStatusChip(r.status)}</td><td>${esc(location ? resultLabels[location.result] || location.result : "Not available")}</td><td>${esc(distance)}</td><td>${esc(new Date(r.recorded_at).toLocaleTimeString())}</td><td>${actions}</td></tr>`;
    }).join("")}</tbody></table></div>`;
}

async function renderUsers(main, role) {
  const users = await api(`/api/users?role=${role}`, { method:"GET" });
  main.innerHTML = `<section class="panel"><div class="panel-head"><h2>${role} management</h2><button id="addUser" class="primary">Add ${role.toLowerCase()}</button></div>
    <div class="toolbar"><input id="userSearch" class="field" placeholder="Search name, username, or ID"></div>
    <div id="userTable"></div></section>
    <dialog id="userDialog"><form id="userForm" method="dialog"><h2>Add ${role.toLowerCase()}</h2>
      <label>Name<input name="name" required></label><label>Username<input name="username" required></label>
      <label>Email<input name="email" type="email" autocomplete="email" placeholder="name@example.com" maxlength="120" required></label>${role==="Student"?'<label>Student ID<input name="student_id"></label>':""}
      <label>Temporary password<input name="password" type="password" minlength="8" required></label>
      <input type="hidden" name="role" value="${role}"><div class="form-actions"><button type="button" id="cancelUser" class="secondary">Cancel</button><button class="primary" type="submit">Create account</button></div></form></dialog>`;
  const userTable=document.querySelector("#userTable");
  function drawUsers(rows) {
    userTable.innerHTML=table(["Name","Username","ID","Status","Action"],rows.map(u=>[
      u.name,u.username,u.student_id||"Not assigned",u.active?"Active":"Inactive",""
    ]));
    userTable.querySelectorAll("tbody tr").forEach((row,index)=>{
      const user=rows[index];
      const button=document.createElement("button");
      button.type="button";
      button.className="text-button";
      button.dataset.toggle=String(user.id);
      button.dataset.active=String(user.active);
      button.textContent=user.active?"Deactivate":"Activate";
      row.lastElementChild.replaceChildren(button);
    });
  }
  drawUsers(users);
  const dialog = document.querySelector("#userDialog");
  document.querySelector("#addUser").onclick = () => dialog.showModal();
  document.querySelector("#cancelUser").onclick = () => dialog.close();
  document.querySelector("#userForm").onsubmit = async event => {
    event.preventDefault(); const d = Object.fromEntries(new FormData(event.currentTarget));
    try { await api("/api/users",{method:"POST",body:JSON.stringify(d)}); dialog.close(); toast(`${role} account created`); renderUsers(main,role); } catch(e){toast(e.message);}
  };
  userTable.addEventListener("click", async event => {
    const b=event.target.closest("[data-toggle]");
    if(!b)return;
    const active = b.dataset.active !== "true";
    try {
      await api(`/api/users/${b.dataset.toggle}`, { method:"PUT", body:JSON.stringify({active}) });
      renderUsers(main,role);
    } catch(error) {
      toast(error.message);
    }
  });
  document.querySelector("#userSearch").oninput = event => {
    const q = event.target.value.toLowerCase();
    const filtered = users.filter(u => [u.name,u.username,u.student_id||""].join(" ").toLowerCase().includes(q));
    drawUsers(filtered);
  };
}

function subjectBrowserMarkup(classes) {
  const sections = [...new Set(classes.map(c => c.section).filter(Boolean))]
    .sort((a, b) => a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" }));
  const years = [...new Set(classes.map(c => c.year_level || "Other"))]
    .sort((a, b) => YEAR_LEVELS.indexOf(a) - YEAR_LEVELS.indexOf(b));
  return `<div class="subject-toolbar">
    <label class="subject-search">Search subjects<input id="subjectSearch" type="search" placeholder="Name, code, section, or instructor"></label>
    <label>Year level<select id="subjectYearFilter"><option value="">All years</option>${years.map(year => `<option value="${esc(year)}">${esc(year === "Other" ? "Other or not specified" : year)}</option>`).join("")}</select></label>
    <label>Section<select id="subjectSectionFilter"><option value="">All sections</option>${sections.map(section => `<option value="${esc(section)}">${esc(section)}</option>`).join("")}</select></label>
    <label>Group by<select id="subjectGroup"><option value="year">Year level</option><option value="section">Section</option><option value="none">No grouping</option></select></label>
    <label>Sort by<select id="subjectSort"><option value="name">Subject name</option><option value="section">Section</option><option value="year">Year level</option><option value="instructor">Instructor</option><option value="code">Course code</option></select></label>
  </div><div id="subjectResults" aria-live="polite"></div>`;
}

function bindSubjectBrowser(main, classes, { isStudent, isAdministrator, emptyMessage }) {
  const results = document.querySelector("#subjectResults");
  const search = document.querySelector("#subjectSearch");
  const yearFilter = document.querySelector("#subjectYearFilter");
  const sectionFilter = document.querySelector("#subjectSectionFilter");
  const groupSelect = document.querySelector("#subjectGroup");
  const sortSelect = document.querySelector("#subjectSort");
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

  function renderCards() {
    const query = search.value.trim().toLowerCase();
    const sortBy = sortSelect.value;
    const groupBy = groupSelect.value;
    const yearIndex = value => {
      const index = YEAR_LEVELS.indexOf(value || "Other");
      return index < 0 ? YEAR_LEVELS.length : index;
    };
    const compare = (left, right) => {
      let result;
      if (sortBy === "year") {
        result = yearIndex(left.year_level) - yearIndex(right.year_level);
      } else {
        const leftValue = sortBy === "section" ? left.section
          : sortBy === "instructor" ? left.instructor : sortBy === "code" ? left.code : left.name;
        const rightValue = sortBy === "section" ? right.section
          : sortBy === "instructor" ? right.instructor : sortBy === "code" ? right.code : right.name;
        result = collator.compare(leftValue || "", rightValue || "");
      }
      if (result === 0) result = collator.compare(left.name || "", right.name || "");
      return result;
    };
    const filtered = classes.filter(course => {
      const searchable = [course.name, course.code, course.section, course.year_level, course.instructor]
        .join(" ").toLowerCase();
      return (!query || searchable.includes(query))
        && (!yearFilter.value || (course.year_level || "Other") === yearFilter.value)
        && (!sectionFilter.value || course.section === sectionFilter.value);
    }).sort(compare);

    if (!classes.length) {
      results.innerHTML = `<p class="muted">${esc(emptyMessage)}</p>`;
      return;
    }
    if (!filtered.length) {
      results.innerHTML = '<p class="muted">No subjects match these filters.</p>';
      return;
    }

    const cardMarkup = course => {
      const requestCount = Number(course.pending_requests) || 0;
      const reviewButton = !isStudent && requestCount
        ? `<button class="secondary" data-enrollment-requests="${course.id}">Review ${requestCount} request${requestCount === 1 ? "" : "s"}</button>`
        : "";
      const requestStatus = course.enrollment_status || "none";
      const action = isStudent
        ? course.enrolled || requestStatus === "approved"
          ? '<span class="chip green">Enrolled</span>'
          : requestStatus === "pending"
            ? '<span class="chip amber">Pending approval</span>'
            : requestStatus === "rejected"
              ? `<span class="chip red">Request declined</span><button class="primary" data-join="${course.id}">Request again</button>`
              : `<button class="primary" data-join="${course.id}">Request enrollment</button>`
        : isAdministrator
          ? `<span class="chip">${course.students} students</span><button class="secondary" data-enroll="${course.id}">Enroll student</button>${reviewButton}`
          : `<span class="chip">${course.students} students</span>${reviewButton}`;
      return `<article class="subject-card">
        <div class="subject-card-banner"><span>${esc(subjectInitials(course.name))}</span><small>${esc(course.year_level || "Other")}</small></div>
        <div class="subject-card-content"><h3>${esc(course.name)}</h3>
          <p><strong>Section</strong> ${esc(course.section)}</p>
          <p><strong>Instructor</strong> ${esc(course.instructor || "Unassigned")}</p>
          <p class="subject-schedule">${esc(course.schedule || "Schedule not set")}${course.room ? ` · ${esc(course.room)}` : ""}</p>
          ${!isStudent && isAdministrator ? `<p class="subject-student-count">${course.students} students enrolled</p>` : ""}
        </div><div class="subject-card-footer">${action}</div>
      </article>`;
    };

    if (groupBy === "none") {
      results.innerHTML = `<div class="subject-grid">${filtered.map(cardMarkup).join("")}</div>`;
    } else {
      const grouped = new Map();
      filtered.forEach(course => {
        const group = groupBy === "year" ? course.year_level || "Other" : course.section || "Section not set";
        if (!grouped.has(group)) grouped.set(group, []);
        grouped.get(group).push(course);
      });
      const groupNames = [...grouped.keys()].sort((left, right) => {
        const result = groupBy === "year"
          ? yearIndex(left) - yearIndex(right)
          : collator.compare(left, right);
        return result;
      });
      results.innerHTML = groupNames.map(group => `<section class="subject-category">
        <div class="subject-category-heading"><h3>${esc(group === "Other" ? "Other or not specified" : group)}</h3><span>${grouped.get(group).length} subjects</span></div>
        <div class="subject-grid">${grouped.get(group).map(cardMarkup).join("")}</div>
      </section>`).join("");
    }

    results.querySelectorAll("[data-join]").forEach(button => {
      button.onclick = async () => {
        button.disabled = true;
        try {
          await api(`/api/classes/${button.dataset.join}/join`, { method: "POST", body: "{}" });
          toast("Enrollment request sent for instructor approval");
          renderClasses(main);
        } catch (error) {
          toast(error.message);
          button.disabled = false;
        }
      };
    });
    results.querySelectorAll("[data-enroll]").forEach(button => {
      button.onclick = async () => {
        const enteredStudentId = prompt("Enter the student's Student ID");
        if (enteredStudentId === null) return;
        const studentId = enteredStudentId.trim();
        if (!studentId) {
          toast("Student ID is required");
          return;
        }
        if (studentId.length > 30) {
          toast("Student ID must be 30 characters or fewer");
          return;
        }
        try {
          await api(`/api/classes/${button.dataset.enroll}/enroll`, {
            method: "POST", body: JSON.stringify({ student_id: studentId }),
          });
          toast("Student enrolled");
          renderClasses(main);
        } catch (error) {
          toast(error.message);
        }
      };
    });
    results.querySelectorAll("[data-enrollment-requests]").forEach(button => {
      button.onclick = async () => {
        const dialog = document.querySelector("#enrollmentRequestsDialog");
        const list = document.querySelector("#enrollmentRequestsList");
        const course = classes.find(item => String(item.id) === button.dataset.enrollmentRequests);
        document.querySelector("#enrollmentRequestsTitle").textContent =
          `Pending requests: ${course.name} (${course.section})`;
        list.innerHTML = '<p class="muted">Loading requests...</p>';
        dialog.showModal();
        try {
          const requests = await api(`/api/classes/${course.id}/enrollment-requests`, { method: "GET" });
          list.innerHTML = requests.length
            ? requests.map(request => `<div class="enrollment-request-row">
                <div><strong>${esc(request.name)}</strong><small>Student ID: ${esc(request.student_id || "Not assigned")}</small></div>
                <div class="enrollment-request-actions">
                  <button class="primary" data-request-decision="approve" data-class="${course.id}" data-enrollment="${request.id}">Approve</button>
                  <button class="danger" data-request-decision="reject" data-class="${course.id}" data-enrollment="${request.id}">Reject</button>
                </div>
              </div>`).join("")
            : '<p class="muted">There are no pending requests for this class.</p>';
        } catch (error) {
          dialog.close();
          toast(error.message);
        }
      };
    });
  }

  [search, yearFilter, sectionFilter, groupSelect, sortSelect].forEach(control => {
    control.addEventListener(control === search ? "input" : "change", renderCards);
  });
  renderCards();
}

async function renderClasses(main) {
  if (currentUser.role === "Student") {
    const classes = await api("/api/classes/catalog", { method: "GET" });
    main.innerHTML = `<section class="panel"><div class="panel-head"><h2>Find a class</h2></div>
      <p class="muted">Browse subjects and request enrollment. Your instructor must approve your request before you are added to the class.</p>
      ${subjectBrowserMarkup(classes)}</section>`;
    bindSubjectBrowser(main, classes, {
      isStudent: true, isAdministrator: false,
      emptyMessage: "No classes are open for enrollment yet. Check back after an instructor creates one.",
    });
    return;
  }

  const classes = await api("/api/classes", { method: "GET" });
  const isAdministrator = currentUser.role === "Administrator";
  const users = isAdministrator ? await api("/api/users?role=Instructor", { method: "GET" }) : [];
  const yearOptions = YEAR_LEVELS.map(year => `<option value="${esc(year)}">${esc(year === "Other" ? "Other or not specified" : year)}</option>`).join("");
  main.innerHTML = `<section class="panel"><div class="panel-head"><h2>${isAdministrator ? "Class management" : "My subject classes"}</h2><button id="addClass" class="primary">Create class</button></div>
    ${subjectBrowserMarkup(classes)}
    <dialog id="classDialog"><form id="classForm"><h2>Create subject class</h2>
      <label>Course code<input name="code" maxlength="40" required></label>
      <label>Subject/course name<input name="name" maxlength="120" required></label>
      <label>Section<input name="section" maxlength="40" required></label>
      <label>Year level<select name="year_level" required><option value="">Select year level</option>${yearOptions}</select></label>
      <label>Room<input name="room" maxlength="60"></label>
      <label>Schedule<input name="schedule" maxlength="120" placeholder="e.g. Mon & Wed · 10:00 AM"></label>
      ${isAdministrator ? `<label>Instructor<select name="instructor_id"><option value="">Unassigned</option>${users.map(user => `<option value="${user.id}">${esc(user.name)}</option>`).join("")}</select></label>` : ""}
      <div class="form-actions"><button type="button" id="cancelClass" class="secondary">Cancel</button><button class="primary">Create class</button></div>
    </form></dialog>
    <dialog id="enrollmentRequestsDialog" aria-labelledby="enrollmentRequestsTitle">
      <div class="panel-head"><h2 id="enrollmentRequestsTitle">Pending enrollment requests</h2><button id="closeEnrollmentRequests" class="secondary" type="button">Close</button></div>
      <div id="enrollmentRequestsList"></div>
    </dialog></section>`;

  document.querySelector("#addClass").onclick = () => document.querySelector("#classDialog").showModal();
  document.querySelector("#cancelClass").onclick = () => document.querySelector("#classDialog").close();
  document.querySelector("#closeEnrollmentRequests").onclick = () => document.querySelector("#enrollmentRequestsDialog").close();
  document.querySelector("#classForm").onsubmit = async event => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(event.currentTarget));
    try {
      await api("/api/classes", { method: "POST", body: JSON.stringify(data) });
      document.querySelector("#classDialog").close();
      toast("Class created");
      renderClasses(main);
    } catch (error) {
      toast(error.message);
    }
  };
  document.querySelector("#enrollmentRequestsList").onclick = async event => {
    const button = event.target.closest("[data-request-decision]");
    if (!button) return;
    button.disabled = true;
    const decision = button.dataset.requestDecision;
    try {
      await api(`/api/classes/${button.dataset.class}/enrollment-requests/${button.dataset.enrollment}`, {
        method: "PUT", body: JSON.stringify({ decision }),
      });
      document.querySelector("#enrollmentRequestsDialog").close();
      toast(decision === "approve" ? "Enrollment request approved" : "Enrollment request rejected");
      renderClasses(main);
    } catch (error) {
      toast(error.message);
      button.disabled = false;
    }
  };
  bindSubjectBrowser(main, classes, {
    isStudent: false, isAdministrator,
    emptyMessage: "No classes have been created.",
  });
}

async function renderAdminMonitoring(main) {
  const data=await api("/api/admin/monitor",{method:"GET"});
  const active=data.sessions.filter(s=>s.status==="active").length;
  const records=data.attendance.map(r=>[r.student,r.student_id||"Not assigned",r.class,r.section,r.status,new Date(r.recorded_at).toLocaleString()]);
  main.innerHTML=`<div class="stats-grid">${stat("Classes",data.classes.length)}${stat("Attendance sessions",data.sessions.length)}${stat("Active sessions",active)}${stat("Recent attendance records",data.attendance.length)}</div>
    <section class="panel"><h2>All classes and enrollment</h2>${data.classes.length?table(["Course","Code","Section","Instructor","Students"],data.classes.map(c=>[c.name,c.code,c.section,c.instructor,c.students])):'<p class="muted">No classes have been created.</p>'}</section>
    <section class="panel"><h2>All attendance sessions</h2>${data.sessions.length?table(["Session","Course","Section","Date","Status","Recorded"],data.sessions.map(s=>[s.title,s.class,s.section,s.session_date,s.status,s.records.length])):'<p class="muted">No attendance sessions have been created.</p>'}</section>
    <section class="panel"><h2>Student attendance monitoring</h2>${table(["Student","Student ID","Course","Section","Status","Recorded"],records)}</section>`;
}

async function renderSessions(main, liveOnly=false) {
  const sessions = await api("/api/sessions",{method:"GET"});
  const classes = await api("/api/classes",{method:"GET"});
  const visible = liveOnly ? sessions.filter(s=>s.status==="active") : sessions;
  main.innerHTML = `<section class="panel"><div class="panel-head"><h2>${liveOnly?"Active attendance":"Attendance sessions"}</h2>${!liveOnly&&currentUser.role==="Instructor"?'<button id="createSession" class="primary">Create session</button>':""}</div>
    ${visible.length ? visible.map(s=>`<article class="session-row"><div><strong>${esc(s.title)}</strong><small>${esc(s.class)} · ${esc(s.section)} · ${esc(s.session_date)} · ${esc(s.status)}</small></div>
      ${s.status==="draft"?`<button class="primary" data-start="${s.id}">Review & start</button>`:s.status==="active"?`<div class="session-actions"><button class="secondary" data-monitor="${s.id}">Monitor</button><button class="danger" data-end="${s.id}">End session</button></div>`:`<span class="chip">${esc(s.status)}</span>`}</article>`).join(""):"<p class=\"muted\">No sessions available.</p>"}</section>
    ${currentUser.role==="Instructor"?`<dialog id="sessionDialog"><form id="sessionForm"><h2>Create attendance session</h2><label>Class<select name="class_id" required><option value="">Select class</option>${classes.map(c=>`<option value="${c.id}">${esc(c.name)} · ${esc(c.section)}</option>`).join("")}</select></label>
      <label>Session title<input name="title" required value="Class Attendance"></label><div class="form-grid"><label>Date<input name="session_date" type="date" required></label><label>Start time<input name="start_time" type="datetime-local" required></label></div>
      <div class="form-grid"><label>Duration (minutes)<input name="duration_minutes" type="number" min="5" max="480" value="60" required></label><label>Late threshold (minutes)<input name="late_threshold_minutes" type="number" min="0" max="240" value="15" required></label></div>
      <div class="form-actions"><button type="button" id="cancelSession" class="secondary">Cancel</button><button class="primary">Create draft</button></div></form></dialog>`:""}`;
  const dialog=document.querySelector("#sessionDialog");
  if(dialog){
    const dateInput=document.querySelector('[name="session_date"]');
    dateInput.value=new Date().toISOString().slice(0,10);
    const timeInput=document.querySelector('[name="start_time"]');
    const now=new Date();now.setSeconds(0,0);timeInput.value=new Date(now-now.getTimezoneOffset()*60000).toISOString().slice(0,16);
    document.querySelector("#createSession").onclick=()=>dialog.showModal();
    document.querySelector("#cancelSession").onclick=()=>dialog.close();
    document.querySelector("#sessionForm").onsubmit=async event=>{
      event.preventDefault();const d=Object.fromEntries(new FormData(event.currentTarget));d.class_id=Number(d.class_id);d.duration_minutes=Number(d.duration_minutes);d.late_threshold_minutes=Number(d.late_threshold_minutes);
      try{await api("/api/sessions",{method:"POST",body:JSON.stringify(d)});dialog.close();toast("Draft session created");renderSessions(main,liveOnly);}catch(e){toast(e.message);}
    };
  }
  document.querySelectorAll("[data-start]").forEach(b=>b.onclick=async()=>{
    const s=sessions.find(x=>x.id===Number(b.dataset.start));
    if(!confirm(`Start "${s.title}" now? The QR token will become active immediately.`))return;
    try{const data=await api(`/api/sessions/${b.dataset.start}/start`,{method:"POST",body:"{}"});toast("Session started");renderLiveMonitor(main,Number(b.dataset.start),data.qr);}catch(e){toast(e.message);}
  });
  document.querySelectorAll("[data-monitor]").forEach(b=>b.onclick=()=>renderLiveMonitor(main,Number(b.dataset.monitor)));
  document.querySelectorAll("[data-end]").forEach(b=>b.onclick=async()=>{if(!confirm("End this attendance session?"))return;try{await api(`/api/sessions/${b.dataset.end}/end`,{method:"POST",body:"{}"});toast("Session ended");renderSessions(main,liveOnly);}catch(e){toast(e.message);}});
}

async function renderLiveMonitor(main, sessionId, qrData) {
  let sessions=await api("/api/sessions",{method:"GET"});
  let s=sessions.find(x=>x.id===sessionId);
  if(!qrData&&s.status==="active"){
    try{const data=await api(`/api/sessions/${sessionId}/start`,{method:"POST",body:"{}"});if(data.qr)qrData=data.qr;}catch(e){}
  }
  main.innerHTML=`<div class="monitor-grid"><section class="panel"><div class="panel-head"><h2>${esc(s.title)}: Live attendance</h2><span class="chip green">${esc(s.status)}</span></div>
    ${qrData?`<img class="session-qr" src="${qrData}" alt="Session QR code">`:"<p class=\"muted\">QR is available while the session is active.</p>"}
    <div class="session-actions"><button id="endMonitor" class="danger">End session</button></div></section>
    <section class="panel"><h2>Live records</h2><p class="muted">Scans with unavailable or uncertain location require your decision. Allow records you verify; deny the others.</p><div id="liveRecords">${liveRecordsMarkup(s.records)}</div></section></div>
    <section class="panel pulse-panel"><h2>Light pulse synchronization</h2><p class="muted">Screen illumination only; this does not mark attendance. Avoid using if you are sensitive to flashing lights.</p>
      <div class="form-grid"><label>Pattern<select id="pulsePattern"><option value="single">Single</option><option value="double">Double</option><option value="wave">Wave</option></select></label><label>Frequency (Hz)<input id="pulseFrequency" type="number" min="0.2" max="2" step="0.1" value="1"></label><label>Flash duration (ms)<input id="pulseDuration" type="number" min="50" max="400" value="200"></label><label>Pulse count<input id="pulseCount" type="number" min="1" max="20" value="3"></label></div>
      <div class="session-actions"><button id="startPulse" class="primary">Start synchronization</button><button id="stopPulse" class="secondary">Stop</button></div><p id="pulseStatus" class="muted">Disconnected</p></section>`;
  document.querySelector("#endMonitor").onclick=async()=>{if(confirm("End this attendance session?")){await api(`/api/sessions/${sessionId}/end`,{method:"POST",body:"{}"});toast("Session ended");navigate("Attendance Sessions");}};
  document.querySelector("#liveRecords").onclick=async event=>{
    const button=event.target.closest("[data-review]");
    if(!button)return;
    const decision=button.dataset.review;
    const action=decision==="allow"?"allow this attendance record":"deny this attendance record";
    if(!confirm(`Are you sure you want to ${action}?`))return;
    button.disabled=true;
    try {
      await api(`/api/attendance/${button.dataset.record}/review`,{method:"POST",body:JSON.stringify({decision})});
      const fresh=await api("/api/sessions",{method:"GET"});
      const item=fresh.find(x=>x.id===sessionId);
      document.querySelector("#liveRecords").innerHTML=liveRecordsMarkup(item.records);
      toast(`Attendance ${decision==="allow"?"approved":"denied"}`);
    } catch(e) { button.disabled=false; toast(e.message); }
  };
  const pulseStatus=document.querySelector("#pulseStatus");
  const startPulse=document.querySelector("#startPulse");
  const stopPulse=document.querySelector("#stopPulse");
  startPulse.disabled=true;
  stopPulse.disabled=true;
  pulseStatus.textContent="Loading synchronization controls...";
  loadExternalScript("https://cdn.socket.io/4.7.5/socket.io.min.js","io").then(()=>{
    if(!pulseStatus.isConnected)return;
    const socket=window.io();
    socket.on("connect",()=>{
      pulseStatus.textContent="Connecting to student devices...";
      socket.emit("join_pulse",{session_id:sessionId});
    });
    socket.on("pulse_status",()=>{
      pulseStatus.textContent="Connected to timing authority";
      startPulse.disabled=false;
      stopPulse.disabled=false;
    });
    socket.on("connect_error",()=>{
      pulseStatus.textContent="Could not connect. Check HTTPS and your network.";
      startPulse.disabled=true;
      stopPulse.disabled=true;
    });
    socket.on("pulse_error",d=>{
      pulseStatus.textContent=d.message;
      startPulse.disabled=true;
      stopPulse.disabled=true;
    });
    socket.on("disconnect",()=>{
      pulseStatus.textContent="Disconnected";
      startPulse.disabled=true;
      stopPulse.disabled=true;
    });
    socket.on("pulse_started",()=>pulseStatus.textContent="Synchronization started");
    socket.on("pulse_stopped",()=>pulseStatus.textContent="Synchronization stopped");
    startPulse.onclick=()=>socket.emit("pulse_control",{session_id:sessionId,action:"start",pattern:document.querySelector("#pulsePattern").value,frequency:Number(document.querySelector("#pulseFrequency").value),flash_duration:Number(document.querySelector("#pulseDuration").value),pulse_count:Number(document.querySelector("#pulseCount").value)});
    stopPulse.onclick=()=>socket.emit("pulse_control",{session_id:sessionId,action:"stop"});
  }).catch(error=>{
    if(pulseStatus.isConnected)pulseStatus.textContent=`Synchronization controls unavailable: ${error.message}`;
  });
  setInterval(async()=>{if(!main.isConnected)return;const fresh=await api("/api/sessions",{method:"GET"});const item=fresh.find(x=>x.id===sessionId);if(item&&item.status==="active"){const old=document.querySelector("#liveRecords");if(old)old.innerHTML=liveRecordsMarkup(item.records);}},3000);
}

function getAttendanceLocation() {
  if (!navigator.geolocation) return Promise.resolve(null);
  return new Promise(resolve => navigator.geolocation.getCurrentPosition(
    position => resolve({
      latitude: position.coords.latitude,
      longitude: position.coords.longitude,
      accuracy: position.coords.accuracy,
    }),
    () => resolve(null),
    { enableHighAccuracy: true, timeout: 10000, maximumAge: 0 }
  ));
}

function renderScanner(main) {
  main.innerHTML=`<div class="scanner-layout"><section class="panel scanner-card"><h2>Scan attendance QR</h2><p class="muted">Allow camera access, then point the camera at the QR code displayed by your instructor. Your location is requested for this scan; only its distance and accuracy are saved. If location is unavailable or inconclusive, your instructor will review the attendance.</p><p id="pulseMessage" class="muted" role="status">Light sync connects when an active session is available. It may flash this screen; avoid using it if you are sensitive to flashing lights.</p><div id="qrReader"></div><p id="scanMessage" class="muted" role="status">Camera not started</p><button id="startScanner" class="primary">Start camera</button></section></div>`;
  let scanInProgress=false;
  document.querySelector("#startScanner").onclick=async event=>{
    const button=event.currentTarget;
    const message=document.querySelector("#scanMessage");
    button.disabled=true;
    message.textContent="Checking camera access… respond to any browser permission prompt.";
    try {
      if(!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
        throw new Error("Camera access requires HTTPS or localhost. Open PUPScan at http://127.0.0.1:5000 and allow camera permission.");
      }
      await loadExternalScript("https://unpkg.com/html5-qrcode@2.3.8/html5-qrcode.min.js","Html5Qrcode");
      const cameras=await Promise.race([
        window.Html5Qrcode.getCameras(),
        new Promise((_,reject)=>setTimeout(()=>reject(new Error("Camera permission is still pending. Respond to the browser prompt or allow camera access in site settings.")),15000))
      ]);
      if(!cameras.length) throw new Error("No camera was detected. Connect or enable a camera and check browser permissions.");
      const camera=cameras.find(c=>/back|rear|environment/i.test(c.label))||cameras[0];
      scanner=new window.Html5Qrcode("qrReader");
      await scanner.start(camera.id,{fps:10,qrbox:{width:250,height:250}},async text=>{
        if(scanInProgress)return;
        scanInProgress=true;
        try {
          const url=new URL(text,location.origin);
          const token=url.searchParams.get("token");
          if(!token) throw new Error("Invalid PUPScan QR code");
          message.textContent="Requesting location to validate this scan…";
          const position=await getAttendanceLocation();
          const result=await api("/api/attendance/scan",{method:"POST",body:JSON.stringify({token,location:position})});
          message.textContent=result.status==="Pending review"
            ? `Attendance submitted for instructor review (location ${result.location_result}).`
            : `Attendance recorded: ${result.status} (location verified).`;
          await scanner.stop();
          await scanner.clear();
          scanner=null;
          button.disabled=true;
          button.textContent="Attendance submitted";
        } catch(e) {
          message.textContent=e.message;
          scanInProgress=false;
        }
      });
      message.textContent=`Camera ready${camera.label?`: ${camera.label}`:""}. Point it at the instructor’s active QR code.`;
      button.textContent="Camera started";
    } catch(e) {
      const errorName=e.name||"";
      if(errorName==="NotAllowedError"||errorName==="PermissionDeniedError") {
        message.textContent="Camera permission was denied. Allow camera access for this site in your browser settings, then try again.";
      } else if(errorName==="NotFoundError"||errorName==="DevicesNotFoundError") {
        message.textContent="No camera was detected. Connect or enable a camera, then try again.";
      } else if(errorName==="NotReadableError"||errorName==="TrackStartError") {
        message.textContent="The camera is busy in another app or tab. Close other camera apps and try again.";
      } else {
        message.textContent=e.message||"Unable to start the camera. Check browser permissions and try again.";
      }
      button.disabled=false;
      button.textContent="Try camera again";
    }
  };
  api("/api/sessions",{method:"GET"}).then(async sessions=>{
    const active=sessions.find(s=>s.status==="active");
    const pulseMessage=document.querySelector("#pulseMessage");
    if(!active) {
      if(pulseMessage)pulseMessage.textContent="No active session for light sync.";
      return;
    }
    await loadExternalScript("https://cdn.socket.io/4.7.5/socket.io.min.js","io");
    if(!pulseMessage?.isConnected)return;
    const socket=window.io();
    socket.on("connect",()=>{
      pulseMessage.textContent="Connecting to light sync...";
      socket.emit("join_pulse",{session_id:active.id});
    });
    socket.on("pulse_status",()=>pulseMessage.textContent="Connected to light sync.");
    socket.on("pulse_error",data=>pulseMessage.textContent=`Light sync unavailable: ${data.message}`);
    socket.on("connect_error",()=>pulseMessage.textContent="Light sync connection failed. Check HTTPS and your network.");
    socket.on("pulse_started",data=>{
      pulseMessage.textContent="Light sync signal received.";
      const timestamp=data.scheduled_at;
      const scheduled=Date.parse(/[zZ]|[+-]\d{2}:\d{2}$/.test(timestamp)?timestamp:`${timestamp}Z`);
      if(!Number.isFinite(scheduled)) {
        pulseMessage.textContent="Light sync received invalid timing data.";
        return;
      }
      const interval=Math.max(200,1000/data.frequency);
      for(let i=0;i<data.pulse_count;i++){
        setTimeout(()=>{
          document.body.classList.add("pulse-flash");
          setTimeout(()=>document.body.classList.remove("pulse-flash"),data.flash_duration);
        },Math.max(0,scheduled-Date.now()+i*interval));
      }
    });
    socket.on("pulse_stopped",()=>pulseMessage.textContent="Light sync stopped.");
  }).catch(error=>{
    const pulseMessage=document.querySelector("#pulseMessage");
    if(pulseMessage)pulseMessage.textContent=`Light sync unavailable: ${error.message}`;
  });
}

async function renderMyAttendance(main) {
  const d=await api("/api/dashboard",{method:"GET"});
  main.innerHTML=`<section class="panel"><div class="panel-head"><h2>My attendance history</h2><span class="chip">${esc(d.percentage+"% attendance")}</span></div>${table(["Class","Status","Recorded"],d.records.map(r=>[r.class,r.status,new Date(r.time).toLocaleString()]))}</section>`;
}

function renderReports(main) {
  main.innerHTML=`<section class="panel"><div class="panel-head"><h2>Attendance reports</h2><a class="primary" href="/api/reports/csv">Download CSV</a></div>
    <p class="muted">Authorized reporting includes daily, weekly, monthly, subject, section, and individual records. CSV export contains all records you are permitted to access.</p><button class="secondary" onclick="window.print()">Print report</button></section>`;
}

async function renderFeedback(main) {
  const classes=await api("/api/classes",{method:"GET"});
  main.innerHTML=currentUser.role==="Student"?`<section class="panel feedback-panel"><h2>Submit class feedback</h2><form id="feedbackForm"><label>Class<select name="class_id" required><option value="">Select class</option>${classes.map(c=>`<option value="${c.id}">${esc(c.name)}</option>`).join("")}</select></label><label>Rating<select name="rating" required><option value="5">5 - Excellent</option><option value="4">4 - Good</option><option value="3">3 - Average</option><option value="2">2 - Poor</option><option value="1">1 - Very poor</option></select></label><label>Comment<textarea name="comment" rows="5" placeholder="Share your feedback"></textarea></label><button class="primary">Submit feedback</button></form></section>`:`<section class="panel"><h2>Class feedback</h2><p class="muted">Feedback summaries are available to instructors and administrators.</p></section>`;
  const form=document.querySelector("#feedbackForm");
  if(form)form.onsubmit=async event=>{event.preventDefault();const d=Object.fromEntries(new FormData(event.currentTarget));d.class_id=Number(d.class_id);d.rating=Number(d.rating);try{await api("/api/feedback",{method:"POST",body:JSON.stringify(d)});toast("Feedback submitted");event.currentTarget.reset();}catch(e){toast(e.message);}};
}

async function renderNotifications(main) {
  const d=await api("/api/dashboard",{method:"GET"});
  main.innerHTML=`<section class="panel"><h2>Notifications</h2>${d.notifications&&d.notifications.length?d.notifications.map(n=>`<div class="activity-row"><span>!</span><div><strong>${esc(n.title)}</strong><small>${esc(n.message)}</small></div></div>`).join(""):"<p class=\"muted\">No notifications.</p>"}</section>`;
}

init();
