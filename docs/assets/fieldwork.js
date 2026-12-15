// This page reads a published snapshot. Only explicit links leave the site.
window.fieldwork = (() => {
  const el = id => document.getElementById(id);
  const section = el("examples");
  const controls = [...el("story-switch").children];
  const filter = el("story-filter");
  const scope = el("story-scope");
  const texas = "texas-bids";
  const crm = "crm-migration";
  const slug = () => location.hash.slice(1);
  const isStory = id => id === texas || id === crm;
  let current = isStory(slug()) ? slug() : texas;
  let data;
  let expanded = false;

  const node = (tag, text, name) => {
    const item = document.createElement(tag);
    item.textContent = text;
    if (name) item.className = name;
    return item;
  };
  function citation(text, href) {
    const link = node("a", text);
    link.href = href;
    link.rel = "noreferrer";
    return link;
  }
  function fundingURL(frn) {
    const params = new URLSearchParams({
      $select: "organization_name,ben,funding_year,funding_request_number,form_471_frn_status_name,form_471_service_type_name,spin_name,contract_expiration_date,has_voluntary_extension",
      funding_request_number: frn, form_version: "Current"
    });
    return "https://datahub.usac.org/resource/qdmp-ygft.json?" + params;
  }
  function date(value) {
    return new Date(value + "T00:00:00Z").toLocaleDateString("en-GB", {
      day: "numeric", month: "short", year: "numeric", timeZone: "UTC"
    });
  }
  const expires = row => row.lines.some(line => line.expiration === "2027-06-30");
  const scopes = {
    [texas]: [
      ["All applicants", () => true],
      ["Contract ending 30 Jun 2027", expires],
      ["Schools and districts", row => row.kind.startsWith("School")],
      ["Libraries", row => row.kind.startsWith("Library")],
      ["No prior funding match", row => !row.lines.length]
    ],
    [crm]: [
      ["All mentions", () => true],
      ["Explicit migration", row => row.migration],
      ["Mention only", row => !row.migration]
    ]
  };

  function filtered() {
    const terms = filter.value.toLowerCase().trim().split(/\s+/);
    const test = scopes[current][scope.selectedIndex][1];
    const rows = current === crm ? data.jobs : data.requests;
    return rows.filter(row => {
      if (!test(row)) return false;
      const fields = current === crm
        ? [data.employer, row.role, row.location, row.migration ? "explicit migration" : "mention only"]
        : [row.applicant, row.kind, row.application, row.ben, ...row.lines.flatMap(
          line => [line.provider, line.frn, line.expiration])];
      const text = fields.join(" ").toLowerCase();
      return terms.every(term => text.includes(term));
    });
  }
  function job(row) {
    const entry = node("div", "", "story-row");
    const role = node("div", "");
    role.append(node("strong", row.role), node("small", row.location));
    const finding = node("div", row.migration
      ? "“We are close to finishing the migration of all CS teams from HubSpot to Salesforce” · Target mid-2027."
      : "Names both products. No explicit change of platform.");
    entry.append(role, finding, citation("Job posting ↗", row.url));
    return entry;
  }
  function application(row) {
    const entry = node("div", "", "story-row");
    const org = node("div", "");
    org.append(node("strong", row.applicant), node("small", row.kind + " · Filed " + date(row.certified)));
    const prior = node("div", "", "prior");
    if (row.lines.length) {
      const details = node("details", "");
      const lines = [...row.lines].sort((a, b) => {
        // Keep the headline date next to the provider whose record carries it.
        const ends = line => line.expiration === "2027-06-30";
        return Number(ends(b)) - Number(ends(a));
      });
      const providers = [...new Set(lines.map(line => line.provider))];
      const summary = node("summary", providers[0] +
        (providers.length > 1 ? " +" + (providers.length - 1) + " more" : ""));
      const count = row.lines.length;
      summary.append(node("small", (expires(row) ? "End date listed for 30 Jun 2027 · " : "") +
        count + (count === 1 ? " funding record" : " funding records")));
      details.append(summary);
      for (const line of lines) {
        const record = node("p", "");
        record.append(citation(line.provider + " ↗", fundingURL(line.frn)), node("small",
          "FRN " + line.frn + " · " + (line.expiration ? "Ends " + date(line.expiration) : "End date unlisted") +
          " · Voluntary extension " + (line.extension || "unknown")));
        details.append(record);
      }
      prior.append(details);
    } else {
      prior.append(node("span", "No matching FY 2026 funding record"));
    }
    const source = citation("Form 470 ↗", row.url);
    source.append(node("small", row.application + " · PDF"));
    entry.append(org, prior, source);
    return entry;
  }
  function render() {
    const jobs = current === crm;
    const rows = filtered();
    const limit = 4;
    const label = jobs ? "postings" : "applicants";
    const total = jobs ? data.jobs.length : data.requests.length;
    el("story-count").textContent = rows.length + " of " + total + " " + label;
    el("story-feedback").textContent = "";
    const table = el("story-table");
    table.replaceChildren();
    if (!rows.length) {
      const reset = node("button", "Clear filters");
      reset.onclick = () => { filter.value = ""; scope.selectedIndex = 0; render(); filter.focus(); };
      table.append(node("p", "No matches in this saved example."), reset);
    } else {
      const head = node("div", "", "story-row story-columns");
      for (const title of jobs ? ["Docplanner role", "What the ad says", "Source"] :
        ["Applicant", "Prior funding · FY 2026", "Request"]) head.append(node("span", title));
      table.append(head, ...rows.slice(0, expanded ? rows.length : limit).map(jobs ? job : application));
    }
    el("story-csv").disabled = !rows.length;
    el("story-more").hidden = rows.length <= limit;
    el("story-more").textContent = expanded ? "Show fewer" : "Show all " + rows.length + " " + label;
  }
  function select(id) {
    current = id;
    const jobs = id === crm;
    for (const button of controls) button.setAttribute("aria-pressed", button.value === id);
    el("example-title").textContent = jobs ? "Who’s moving from HubSpot to Salesforce?"
      : "Who asked for internet service in Texas?";
    el("story-run").href = "workflows.html#" + (jobs ? "recipe/crm-migration" : "erate");
    el("story-run").firstChild.textContent = jobs ? "Change board or phrase " : "Change state or dates ";
    el("story-answer").textContent = jobs
      ? "Docplanner. Six of its 28 postings mentioned both tools. Only one described the migration, and the clue was in the job description."
      : "30 schools, districts and libraries filed December 8–14. Of the 28 with prior funding, 23 had a contract listing June 30, 2027 as its end date.";
    el("story-limit").textContent = jobs
      ? "One employer’s Ashby board, reviewed on 15 Dec 2026. The workflow searches for the phrase “HubSpot to Salesforce”. Postings can close and plans can change."
      : "USAC · Texas FY 2027 E-rate internet requests certified 8–14 Dec 2026. Matched by billed entity number. A prior contract end is neither a bid deadline nor evidence of a switch.";
    filter.placeholder = jobs ? "Role or location" : "Applicant, provider or filing number";
    filter.value = "";
    expanded = false;
    scope.replaceChildren(...scopes[id].map(([title]) => new Option(title)));
    if (data) render();
  }
  function download() {
    const jobs = current === crm;
    const header = jobs ? ["Employer", "Role", "Location", "Explicit migration", "Posting", "Observed"]
      : ["Applicant", "Kind", "BEN", "Application", "Certified", "Form 470", "FY 2026 provider",
        "Contract end", "Voluntary extension", "FRN", "Funding record", "Observed"];
    const rows = filtered().flatMap(row => jobs
      ? [[data.employer, row.role, row.location, row.migration ? "Yes" : "No", row.url, data.observed]]
      : (row.lines.length ? row.lines : [null]).map(line => [row.applicant, row.kind, row.ben,
        row.application, row.certified, row.url, line ? line.provider : "No match", line?.expiration,
        line?.extension, line?.frn, line && fundingURL(line.frn), data.observed]));
    const quote = value => '"' + String(value ?? "").replace(/^\s*[=+\-@]/, "'$&").replaceAll('"', '""') + '"';
    const csv = [header, ...rows].map(row => row.map(quote).join(",")).join("\r\n");
    const link = node("a", "");
    link.download = "pergamon-" + current + ".csv";
    link.href = URL.createObjectURL(new Blob([csv], { type: "text/csv;charset=utf-8" }));
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    el("story-feedback").textContent = rows.length + " rows exported" +
      (jobs ? "." : ". Each prior funding record gets a row. Applicants without a match are included.");
  }

  function exampleFor(value) {
    if (/[/@]|\w\.\w/.test(value)) return null;
    if (/\b(?:crm migrations?|hubspot (?:to |and )?salesforce)\b/i.test(value)) return crm;
    if (/\btexas\b/i.test(value) && /\b(?:internet|e-?rate|470|broadband)\b/i.test(value)) return texas;
    return null;
  }
  function search(value, sources = false) {
    const match = exampleFor(value);
    section.hidden = sources || (!!value.trim() && !match);
    if (match && match !== current) select(match);
    return !!match && !!data;
  }
  function openStory(id) {
    section.hidden = false;
    if (id !== current) select(id);
    el("example-title").focus({preventScroll:true});
    section.scrollIntoView();
  }
  function restore() {
    if (isStory(slug()) || slug() === "examples") openStory(isStory(slug()) ? slug() : current);
  }
  for (const button of controls) {
    button.onclick = () => {
      if (current === button.value) return;
      select(button.value);
      history.pushState(null, "", location.pathname + "#" + current);
    };
  }
  window.addEventListener("hashchange", restore);
  document.querySelector('a[href="#examples"]').addEventListener("click", event => {
    if (!event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) section.hidden = false;
  });
  filter.oninput = scope.onchange = () => { expanded = false; render(); };
  el("story-more").onclick = () => {
    expanded = !expanded;
    render();
    if (!expanded) section.scrollIntoView();
  };
  el("story-csv").onclick = download;
  el("story-share").onclick = async () => {
    const link = location.origin + location.pathname + "#" + current;
    try {
      await navigator.clipboard.writeText(link);
      el("story-feedback").textContent = "Link copied. It opens the full example without your filters.";
    } catch {
      el("story-feedback").textContent = "Copy this link to the full example · " + link;
    }
  };
  el("story-agent").onclick = () => {
    const jobs = current === crm;
    const task = jobs ? "workflow hiring" : "workflow erate";
    const inputs = jobs ? {provider:"ashby", board:"docplanner", description:"HubSpot to Salesforce"}
      : {state:"TX", funding_year:2027, start_date:"2026-12-08", end_date:"2026-12-14", page:1};
    el("agent-prompt").textContent = "Use Pergamon plan with " + JSON.stringify({task, inputs}) +
      ". Pass workflow.research to research for an offline preview. Then run with preview=false and fresh=true. " +
      (jobs ? "Quote the matching passage, link the job and distinguish a planned migration from a completed one."
        : "Repeat for each page with the same limit until you cover coverage.total applications. Group the funding records by billed entity. Link each Form 470 and cite prior vendors, contract ends and extension flags. Keep unmatched applicants. Do not infer bid deadlines.") +
      " Report any gaps. Save each recipe and snapshot for comparison on the next run.";
    el("agent-dialog").showModal();
  };
  el("agent-setup").onclick = () => {
    el("agent-dialog").close();
    document.querySelector("[data-connect]").click();
  };
  select(current);
  fetch("assets/fieldwork.json").then(response => {
    if (!response.ok) throw new Error("Saved records unavailable");
    return response.json();
  }).then(snapshot => {
    data = snapshot;
    for (const row of data.requests) row.lines = data.funding.filter(line => line.ben === row.ben);
    el("story-date").textContent = "Saved " + date(data.observed);
    render();
    el("story-data").hidden = false;
    el("story-loading").hidden = true;
    restore();
  }).catch(() => {
    el("story-loading").prepend("Couldn’t display these rows. ");
  });
  return {
    search,
    openQuestion(value) {
      const match = exampleFor(value);
      if (!match || !data) return false;
      select(match);
      if (match === texas && /\bjune\s+30,?\s+2027\b/i.test(value)) scope.selectedIndex = 1;
      if (match === crm && /\b(?:switching|moving|migrating)\b/i.test(value)) scope.selectedIndex = 1;
      render();
      openStory(match);
      return true;
    }
  };
})();
