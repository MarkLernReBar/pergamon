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
  let featureCard;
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
  // Citation builders mirror the saved queries in the evidence packet byte for byte
  // (checked by scripts/acceptance/fieldwork.py and tests/test_fieldwork.py).
  function fundingURL(frn) {
    const params = new URLSearchParams({
      $select: "funding_request_number,ben,form_version,funding_year,form_471_frn_status_name,spin_name,contract_expiration_date,has_voluntary_extension,total_pre_discount_costs,funding_commitment_request,total_authorized_disbursement",
      funding_request_number: frn, form_version: "Current"
    });
    return "https://datahub.usac.org/resource/qdmp-ygft.json?" + params;
  }
  function requestURL(application) {
    const params = new URLSearchParams({
      $select: "application_number,billed_entity_number,certified_date_time,allowable_contract_date,rfp_identifier,rfp_documents",
      application_number: application
    });
    return "https://datahub.usac.org/resource/jt8s-3q52.json?" + params;
  }
  const money = value => new Intl.NumberFormat("en-US", {style: "currency", currency: "USD"}).format(Number(value));
  function stamp(value) {
    const at = new Date(value);
    return at.toLocaleDateString("en-GB", {day: "numeric", month: "long", year: "numeric", timeZone: "America/Chicago"}) +
      ", " + at.toLocaleTimeString("en-US", {hour: "numeric", minute: "2-digit", timeZone: "America/Chicago"});
  }
  function fileName(url) {
    return decodeURIComponent(url.split("#")[0].split("/").pop().replace(/^\d+-/, ""));
  }
  function date(value) {
    return new Date(value + "T00:00:00Z").toLocaleDateString("en-GB", {
      day: "numeric", month: "short", year: "numeric", timeZone: "UTC"
    });
  }
  function longDate(value) {
    return new Date(value + "T00:00:00Z").toLocaleDateString("en-GB", {
      day: "numeric", month: "long", year: "numeric", timeZone: "UTC"
    });
  }
  const expires = row => row.lines.some(line => line.expiration === "2027-06-30");
  const scopes = {
    [texas]: [
      ["All applicants", () => true],
      ["With bid documents", row => (row.documents || []).length > 0],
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
    const middle = node("div", "");
    const prior = node("div", "", "prior");
    if (row.lines.length) {
      const cost = node("p", "", "cost");
      cost.append("FY 2026 pre-discount ", node("b", money(row.cost)), ", across " +
        row.lines.length + (row.lines.length === 1 ? " record:" : " records:"));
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
          money(line.cost) + " · FRN " + line.frn + " · " +
          (line.expiration ? "Ends " + date(line.expiration) : "End date unlisted") +
          " · Voluntary extension " + (line.extension || "unknown")));
        details.append(record);
      }
      prior.append(cost, details);
    } else {
      prior.append(node("span", "No matching FY 2026 funding record"));
    }
    middle.append(prior);
    const documents = row.documents || [];
    if (documents.length) {
      const files = node("details", "", "docs");
      const summary = node("summary", "Bid documents");
      summary.append(node("small", documents.length + " posted on USAC"));
      files.append(summary);
      for (const doc of documents) {
        const record = node("p", "");
        record.append(citation(doc.file + " ↗", doc.url), node("small", "Posted " + date(doc.posted)));
        files.append(record);
      }
      middle.append(files);
    }
    const source = citation("Form 470 ↗", row.url);
    source.append(node("small", row.application + " · PDF"));
    entry.append(org, middle, source);
    return entry;
  }
  function feature(row) {
    // Editorial callout for the one applicant whose dates were read in the
    // original documents. Rendered from the saved timeline, not inferred.
    const card = node("div", "", "story-feature");
    card.append(node("h3", "When are Klein ISD proposals due?"));
    const lead = node("p", "");
    lead.append("The original solicitation set a proposal deadline of " +
      stamp(row.timeline.proposals_due) + " Central Time, with questions due " +
      stamp(row.timeline.questions_due) + " Central Time.");
    const pages = node("ul", "");
    for (const cited of row.timeline.evidence) {
      const [base, page] = cited.split("#page=");
      const item = node("li", "");
      item.append(citation(fileName(base) + ", page " + page, cited));
      pages.append(item);
    }
    const close = node("p", "");
    close.append("USAC lists " + longDate(row.allowable) + " as the earliest allowable contract date. Check for updates at ");
    close.append(citation("the district’s bid page", row.timeline.check_amendments_at));
    close.append(".");
    card.append(lead, pages, close, node("p",
      "We checked the original dates for Klein ISD only. Other applicants need individual review.",
      "note"));
    const recipe = citation("Download the investigation recipe ↓", "recipes/texas-internet.json");
    recipe.download = "texas-internet.json";
    card.append(recipe);
    return card;
  }
  function render() {
    const jobs = current === crm;
    const rows = filtered();
    if (featureCard) featureCard.hidden = jobs || !rows.some(row => row.timeline);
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
      : "30 schools, districts and libraries filed December 8–14. Twenty posted 54 bid documents. The 28 applicants with earlier funding reported $2,312,894.40 in prior-year costs before discounts.";
    el("story-limit").textContent = jobs
      ? "One employer’s Ashby board, reviewed on 15 Dec 2026. The workflow searches for the phrase “HubSpot to Salesforce”. Postings can close and plans can change."
      : "USAC · Texas FY 2027 E-rate internet requests certified 8–14 Dec 2026, matched by billed entity number. Costs count each prior funding request once, before discounts. They cannot establish payments, budgets or new bid values. We checked the original deadline for Klein ISD only. Consult amendments before relying on it.";
    filter.placeholder = jobs ? "Role or location" : "Applicant, provider or filing number";
    filter.value = "";
    expanded = false;
    scope.replaceChildren(...scopes[id].map(([title]) => new Option(title)));
    if (data) render();
  }
  function download() {
    const jobs = current === crm;
    const header = jobs ? ["Employer", "Role", "Location", "Explicit migration", "Posting", "Observed"]
      : ["Applicant", "Kind", "BEN", "Application", "Certified", "Allowable contract date",
        "FY 2026 cost (USD, pre-discount)", "Bid documents", "Prior provider", "Contract end",
        "Voluntary extension", "FRN", "Form 470", "Funding record", "Request source", "Observed"];
    const rows = filtered().flatMap(row => {
      if (jobs) {
        return [[data.employer, row.role, row.location, row.migration ? "Yes" : "No", row.url, data.observed]];
      }
      // Application-level amounts and document links stay on the first row of
      // each applicant so spreadsheet totals sum once, not per attachment.
      const documents = (row.documents || []).map(doc => doc.url).join("; ");
      const [applicant, kind, ben, application, certified, allowable, pdf, source] =
        [row.applicant, row.kind, row.ben, row.application, row.certified, row.allowable,
          row.url, requestURL(row.application)];
      const context = index => index === 0 ? [row.cost ?? "", documents] : ["", ""];
      if (!row.lines.length) {
        return [[applicant, kind, ben, application, certified, allowable, ...context(0),
          "No match", "", "", "", pdf, "", source, data.observed]];
      }
      return row.lines.map((line, index) => [applicant, kind, ben, application, certified,
        allowable, ...context(index), line.provider, line.expiration, line.extension, line.frn,
        pdf, fundingURL(line.frn), source, data.observed]);
    });
    const quote = value => '"' + String(value ?? "").replace(/^\s*[=+\-@]/, "'$&").replaceAll('"', '""') + '"';
    const csv = [header, ...rows].map(row => row.map(quote).join(",")).join("\r\n");
    const link = node("a", "");
    link.download = "pergamon-" + current + ".csv";
    link.href = URL.createObjectURL(new Blob([csv], { type: "text/csv;charset=utf-8" }));
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    el("story-feedback").textContent = rows.length + " rows exported" +
      (jobs ? "." : ". Each funding record gets a row. Cost and documents appear once per applicant. Applicants without a match are included.");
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
        : "Repeat for each page with the same limit until you cover coverage.total applications. Group the funding records by billed entity. Link each Form 470 and cite prior vendors, contract ends, extension flags and pre-discount costs. Keep unmatched applicants. Twenty applications posted bid documents. Search for labels like “Submission Deadline” and “Deadline for Submission”. Read the document itself with MCP research(topic=\"document\", query=\"deadline for\", inputs={\"url\": \"<attachment url>\"}) and quote the page. Distinguish the earliest contract date from the deadline. Check amendments for any change to the proposal deadline.") +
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
    const featured = data.requests.find(row => row.timeline);
    if (featured) {
      featureCard = feature(featured);
      featureCard.hidden = current !== texas;
      el("story-table").before(featureCard);
    }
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
      if (match === texas && /\bjune\s+30,?\s+2027\b/i.test(value)) scope.selectedIndex = 2;
      if (match === crm && /\b(?:switching|moving|migrating)\b/i.test(value)) scope.selectedIndex = 1;
      render();
      openStory(match);
      return true;
    }
  };
})();
