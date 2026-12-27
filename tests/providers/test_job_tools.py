from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any, get_args

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import (
    InvalidOptions,
    ResourceNotFound,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamResponseTooLarge,
)
from pergamon.http import HttpGateway
from pergamon.primitives import JobPosting
from pergamon.providers import job_tools
from pergamon.providers.job_tools import build_adapters

USED, ASKED, OPTION, NAMED = "used_here", "experience_asked", "one_option", "named_only"
MENTIONED = "tools.mentioned"

# Ads written for this test. Every company and person in them is made up.
ADS: list[tuple[str, str, dict[str, str]]] = [
    (
        "SOC Analyst II",
        "<p>Bramblewick Bank is hiring.</p><h3>What you'll do</h3><ul><li>Monitor and "
        "triage alerts in our Splunk Enterprise Security platform.</li><li>Tune CrowdStrike"
        " Falcon policies.</li></ul>",
        {"Splunk": USED, "CrowdStrike Falcon": USED},
    ),
    (
        "Security Engineer",
        "<h3>Requirements</h3><ul><li>3+ years of experience with a SIEM such as Splunk, "
        "Microsoft Sentinel, QRadar or similar.</li></ul>",
        {"Splunk": OPTION, "Microsoft Sentinel": OPTION, "IBM QRadar": OPTION},
    ),
    (
        "Detection Engineer",
        "<h3>Responsibilities</h3><ul><li>Write KQL detections in Sentinel and maintain "
        "Logic Apps playbooks.</li><li>Lead our migration from Splunk to Microsoft "
        "Sentinel.</li></ul>",
        {"Microsoft Sentinel": USED, "Splunk": USED},
    ),
    (
        "Network Administrator",
        "<p>You will manage Cisco Meraki switches, SentinelOne agents and FortiGate firewalls.</p>",
        {"SentinelOne": USED, "Fortinet FortiGate": USED},
    ),
    (
        "Reporter",
        "<p>The Harbor Chronicle and the Valley Sentinel are looking for a reporter with a "
        "sense of threat and danger.</p>",
        {},
    ),
    (
        "Systems Engineer, Missile Programs",
        "<p>Support the Sentinel missile program and security accreditation.</p>",
        {},
    ),
    (
        "Cloud Security Engineer",
        "<h3>Nice to have</h3><ul><li>Experience with Wiz or Prisma "
        "Cloud</li><li>Familiarity with Snyk</li></ul>",
        {"Wiz": OPTION, "Prisma Cloud": OPTION, "Snyk": ASKED},
    ),
    (
        "Site Reliability Engineer",
        "<p>We use Datadog, PagerDuty and Terraform every day.</p><p>You know Kubernetes.</p>",
        {"Datadog": USED, "PagerDuty": USED},
    ),
    (
        "SRE",
        "<h2>Our stack</h2><ul><li>AWS</li><li>Datadog</li><li>Sumo Logic</li></ul>",
        {"Datadog": USED, "Sumo Logic": USED},
    ),
    (
        "Backend Engineer",
        "<p>Our search runs on Elasticsearch and Elastic Beanstalk hosts the API.</p>",
        {"Elasticsearch": USED},
    ),
    (
        "Platform Engineer",
        "<p>We ship logs to Elastic and build dashboards in Kibana.</p>",
        {"Elastic": USED, "Elasticsearch": USED},
    ),
    (
        "Yoga Instructor",
        "<p>Teach classes with elastic bands. Our wizards of wellness love a Duo class.</p>",
        {},
    ),
    (
        "Security Analyst",
        "<ul><li>Work with our third-party managed security service provider to resolve "
        "incidents.</li></ul>",
        {"Outside monitoring service, provider not named": USED},
    ),
    (
        "IT Manager",
        "<p>You will be the main contact for Arctic Wolf, who provide our 24x7 monitoring.</p>",
        {"Arctic Wolf": NAMED},
    ),
    (
        "Threat Hunter",
        "<p>We need bug hunters and threat hunters who expel attackers. A panther-like "
        "instinct helps.</p>",
        {},
    ),
    (
        "Security Engineer",
        "<p>Hands-on with Exabeam, LogRhythm and Cribl required.</p>",
        {"Exabeam": ASKED, "LogRhythm": ASKED, "Cribl": ASKED},
    ),
    (
        "Registered Nurse",
        "<h3>Preferred</h3><ul><li>Epic experience preferred.</li><li>Patient care in a "
        "hospital setting.</li></ul>",
        {"Epic": ASKED},
    ),
    (
        "Game Designer",
        "<p>Build epic worlds. Experience with Epic Games tools and Unreal Engine.</p>",
        {},
    ),
    (
        "Scrum Master",
        "<p>Break Epics into stories in our software tools. Epic ownership is a must.</p>",
        {},
    ),
    (
        "Medical Assistant",
        "<ul><li>Document patient visits in eClinicalWorks.</li><li>Room patients.</li></ul>",
        {"eClinicalWorks": USED},
    ),
    (
        "EHR Analyst (Epic or Cerner)",
        "<p>Build order sets for our hospitals.</p>",
        {"Epic": OPTION, "Oracle Health (Cerner)": OPTION},
    ),
    (
        "Nurse Manager",
        "<p>Our community hospital runs on MEDITECH Expanse.</p>",
        {"MEDITECH": USED},
    ),
    (
        "LPN, Skilled Nursing",
        "<p>Charting in PointClickCare. Kindness is required.</p>",
        {"PointClickCare": NAMED},
    ),
    (
        "Dental Front Desk",
        "<p>Experience with Dentrix or Eaglesoft is a plus.</p>",
        {"Dentrix": OPTION, "Eaglesoft": OPTION},
    ),
    (
        "Behavioral Health Clinician",
        "<p>Must write therapy notes on time. We are in the process of moving from Kipu to "
        "Netsmart.</p>",
        {"Kipu": USED, "Netsmart": USED},
    ),
    (
        "Medical Biller",
        "<p>Bill claims through athenaOne and AdvancedMD for two clinics.</p>",
        {"athenahealth": NAMED, "AdvancedMD": NAMED},
    ),
    (
        "Staff Accountant, Hotels",
        "<ul><li>Direct experience with M3 or ProfitSword is required.</li></ul><p>We "
        "manage 40 hotels.</p>",
        {"M3": OPTION, "ProfitSword": OPTION},
    ),
    (
        "Hotel Controller",
        "<ul><li>Post daily revenue to M3 Accounting Core.</li><li>Review ProfitSword "
        "reports.</li></ul>",
        {"M3": USED, "ProfitSword": USED},
    ),
    (
        "iOS Developer",
        "<p>You get a laptop with an M3 chip. We build hotel apps and accounting software.</p>",
        {},
    ),
    (
        "Front Desk Agent",
        "<p>Check guests in using Opera Cloud at our hotel. Mews experience is helpful.</p>",
        {"Oracle OPERA": USED, "Mews": ASKED},
    ),
    (
        "Stage Manager, Opera",
        "<p>Manage rehearsals at the city Opera House near a hotel.</p>",
        {},
    ),
    (
        "Real Estate Agent",
        "<p>Convert old mews houses into hotel rooms. Knowledge of London helps.</p>",
        {},
    ),
    (
        "Estimator, Machine Shop",
        "<h3>Qualifications</h3><ul><li>Experience with shop software (JobBOSS, Epicor, E2,"
        " SAP, Plex, etc.)</li><li>CNC background</li></ul>",
        {
            "JobBOSS": OPTION,
            "Epicor": OPTION,
            "E2 Shop System": OPTION,
            "SAP": OPTION,
            "Plex": OPTION,
        },
    ),
    (
        "Production Planner",
        "<ul><li>Release work orders in our ERP (JobBOSS2) for the CNC cell.</li></ul>",
        {"JobBOSS": USED},
    ),
    (
        "Immigration Paralegal",
        "<p>Prepare E2 visa filings for owners of machine shops.</p>",
        {},
    ),
    (
        "QA Engineer",
        "<p>Write E2E tests for our manufacturing software.</p>",
        {},
    ),
    (
        "Purchasing Agent",
        "<p>You will enter purchase orders in Global Shop Solutions.</p>",
        {"Global Shop Solutions": USED},
    ),
    (
        "CNC Programmer",
        "<p>Walk the global shop floor every day.</p>",
        {},
    ),
    (
        "Millwork Drafter",
        "<ul><li>Two years of Microvellum or Cabinet Vision experience.</li></ul>",
        {"Microvellum": OPTION, "Cabinet Vision": OPTION},
    ),
    (
        "Bookkeeper",
        "<p>We use QuickBooks Online. Knowledge of Sage 100 is a plus.</p>",
        {"QuickBooks": USED, "Sage": ASKED},
    ),
    (
        "Herbalist",
        "<p>Harvest sage and give sage advice to customers. Handle accounting for the stall.</p>",
        {},
    ),
    (
        "Controller",
        "<p>Lead the replacement of QuickBooks with NetSuite.</p>",
        {"QuickBooks": USED, "Oracle NetSuite": USED},
    ),
    (
        "AP Clerk",
        "<p>Process invoices in Sage Intacct and Bill.com.</p>",
        {"Sage Intacct": USED, "Bill.com": USED},
    ),
    (
        "Leasing Agent",
        "<p>Our portfolio is managed in Yardi Voyager.</p>",
        {"Yardi": USED},
    ),
    (
        "Property Manager",
        "<p>AppFolio, Buildium or similar software experience preferred.</p>",
        {"AppFolio": OPTION, "Buildium": OPTION},
    ),
    (
        "Guest Services, Vacation Rentals",
        "<ul><li>Track guest requests in the system.</li><li>Experience with Track or "
        "Guesty.</li></ul>",
        {"Track": OPTION, "Guesty": OPTION},
    ),
    (
        "Track Coach",
        "<p>Coach track and field. Experience with a rental van helps.</p>",
        {},
    ),
    (
        "Superintendent",
        "<p>Log in to the client's ServiceChannel portal to close work orders.</p>",
        {"ServiceChannel": NAMED},
    ),
    (
        "Project Manager, Construction",
        "<p>Manage RFIs and submittals in Procore.</p>",
        {"Procore": USED},
    ),
    (
        "HVAC Dispatcher",
        "<p>Dispatch technicians with ServiceTitan.</p>",
        {"ServiceTitan": USED},
    ),
    (
        "Support Agent",
        "<p>Provide service now and always. Service channel growth is key.</p>",
        {},
    ),
    (
        "Diesel Mechanic",
        "<p>We run Karmak in the shop, so you will clock in on a tablet.</p>",
        {"Karmak": USED},
    ),
    (
        "Mechanic",
        "<p>Work in a clean bay with modern lifts.</p>",
        {},
    ),
    (
        "Dumpster Driver",
        "<p>Follow your route in the Docket app and dump roll-off dumpsters.</p>",
        {"Docket": NAMED},
    ),
    (
        "Legal Clerk",
        "<p>Manage the court Docket and use the case software.</p>",
        {},
    ),
    (
        "Pool Technician",
        "<p>Log chemicals in Pool Brain after each pool visit.</p>",
        {"Pool Brain": USED},
    ),
    (
        "Flooring Sales",
        "<p>RFMS experience required.</p>",
        {"RFMS": ASKED},
    ),
    (
        "Restaurant Manager",
        "<p>We do not use Toast. Breakfast toast is free. Our POS is Aloha.</p>",
        {"Aloha": USED, "Toast": NAMED},
    ),
    (
        "Line Cook",
        "<p>Make toast and eggs. Aloha spirit required.</p>",
        {},
    ),
    (
        "Help Desk Technician",
        "<p>No ServiceNow experience needed. We train you on Freshservice.</p>",
        {"ServiceNow": NAMED, "Freshservice": NAMED},
    ),
    (
        "Security Consultant",
        "<p>Deploy Splunk and Exabeam for our customers.</p>",
        {"Splunk": NAMED, "Exabeam": NAMED},
    ),
    (
        "IT Support",
        "<p>Reset passwords in Okta and Entra ID, and enroll laptops in Intune.</p>",
        {"Okta": NAMED, "Microsoft Entra ID": NAMED, "Microsoft Intune": NAMED},
    ),
    (
        "Compliance Lead",
        "<p>Own our SOC 2 program in Vanta.</p>",
        {"Vanta": USED},
    ),
    (
        "Splunk Administrator",
        "<p>Join a small team.</p>",
        {"Splunk": USED},
    ),
    (
        "Recruiter",
        "<p>Email jobs@splunk.com or see www.datadog.com for details.</p>",
        {},
    ),
    (
        "Rental Manager",
        "<p>Track late vacation guests in our PMS.</p>",
        {},
    ),
    (
        "Cloud Engineer",
        "<p>We use Splunk Observability Cloud and Datadog Cloud SIEM.</p>",
        {"Splunk Observability": USED, "Datadog Cloud SIEM": USED},
    ),
    (
        "Senior Security Engineer",
        "<p><strong>Requirements:</strong></p><p>- 5 or more years with QRadar</p><p>- "
        "Knowledge of Tenable and Qualys scanning</p>",
        {"IBM QRadar": ASKED, "Tenable Nessus": ASKED, "Qualys": ASKED},
    ),
    (
        "Incident Responder",
        "<p>Our SOC uses Google SecOps and Tines to automate response.</p>",
        {"Google SecOps (Chronicle)": USED, "Tines": USED},
    ),
    (
        "Infrastructure Engineer",
        "<ul><li>Administer Zabbix, SolarWinds and Okta.</li></ul>",
        {"Zabbix": USED, "SolarWinds": USED, "Okta": USED},
    ),
    (
        "Data Engineer",
        "<p>Vector maths and chronicle data. A tenable plan is needed.</p>",
        {},
    ),
    (
        "Clinic Manager",
        "<p>The practice is switching from Kareo to ModMed this year.</p>",
        {"Tebra (Kareo)": USED, "ModMed": USED},
    ),
    (
        "Home Health Nurse",
        "<p><b>What you need</b></p><ul><li>Homecare Homebase (HCHB) preferred</li></ul>",
        {"Homecare Homebase": ASKED},
    ),
    (
        "Pharmacy Tech",
        "<p>Knowledge of Epic Willow, Cerner or Meditech.</p>",
        {"Epic": OPTION, "Oracle Health (Cerner)": OPTION, "MEDITECH": OPTION},
    ),
    (
        "Night Auditor",
        "<p>Run the night audit in choiceADVANTAGE and balance the drawer.</p>",
        {"Choice Advantage": USED},
    ),
    (
        "Regional Hotel Accountant",
        "<p>Accounting is done in M3, and labor is tracked in Hotel Effectiveness.</p>",
        {"M3": NAMED, "Hotel Effectiveness": NAMED},
    ),
    (
        "Machinist",
        "<p>Clock into jobs in MIE Trak. MIE Trak is our ERP and quality system.</p>",
        {"MIE Trak Pro": USED},
    ),
    (
        "Buyer",
        "<p>Proficiency in SAP is a must.</p>",
        {"SAP": ASKED},
    ),
    (
        "Accounting Manager",
        "<p>Experience with an ERP, for example NetSuite, Acumatica, or Dynamics 365.</p>",
        {"Oracle NetSuite": OPTION, "Acumatica": OPTION, "Microsoft Dynamics": OPTION},
    ),
    (
        "Community Manager",
        "<p>Entrata or Yardi experience a plus. On-site gym.</p>",
        {"Entrata": OPTION, "Yardi": OPTION},
    ),
    (
        "Vacation Rental Reservationist",
        "<p>You will use Streamline VRS and Hostaway daily to look after guests in our cabins.</p>",
        {"Streamline": USED, "Hostaway": USED},
    ),
    (
        "Move Coordinator",
        "<p>Book moves in MoveitPro. Prior household goods experience is welcome.</p>",
        {"MoveitPro": USED},
    ),
    (
        "Roll-off Dispatcher",
        "<p>Schedule dumpsters using CurbWaste.</p>",
        {"CurbWaste": USED},
    ),
    (
        "Maintenance Planner",
        "<p>Plan preventive work in MaintainX or another CMMS.</p>",
        {"MaintainX": OPTION},
    ),
    (
        "Quality Manager, Food Plant",
        "<p>Maintain HACCP records in FoodLogiQ and TraceGains.</p>",
        {"FoodLogiQ": USED, "TraceGains": USED},
    ),
    (
        "Service Writer",
        "<p>We're a busy diesel shop on Karmak software.</p>",
        {"Karmak": NAMED},
    ),
    (
        "DevOps Engineer",
        "<h3>Tools you'll use</h3><p>Grafana, Prometheus, Sentry, PagerDuty</p>",
        {"Grafana": USED, "Prometheus": USED, "Sentry": USED, "PagerDuty": USED},
    ),
    (
        "Identity Engineer",
        "<p>Replace SailPoint with Saviynt across the company.</p>",
        {"SailPoint": USED, "Saviynt": USED},
    ),
    (
        "Security Architect",
        "<ul><li>Deep knowledge of Palo Alto and Zscaler network security</li></ul>",
        {"Palo Alto firewalls": ASKED, "Zscaler": ASKED},
    ),
    (
        "Office Manager",
        "<p>Based in our Palo Alto office. Gusto for life. A duo of kittens.</p>",
        {},
    ),
    (
        "Sales Manager",
        "<p>Ramp up fast. Clover and lightspeed growth await.</p>",
        {},
    ),
    (
        "Cashier",
        "<p>Ring up guests on Toast POS.</p>",
        {"Toast": NAMED},
    ),
    (
        "Sr. SOC Lead",
        "<p>You will own Elastic Security, i.e. detection rules and agents. Must know EDR "
        "tools (CrowdStrike, SentinelOne, Defender for Endpoint).</p>",
        {
            "Elastic": USED,
            "CrowdStrike Falcon": OPTION,
            "SentinelOne": OPTION,
            "Microsoft Defender": OPTION,
        },
    ),
    (
        "Fleet Manager",
        "<p>Monitor drivers with Samsara.</p>",
        {"Samsara": USED},
    ),
    (
        "Payroll Specialist",
        "<p>Process bi-weekly payroll through ADP Workforce Now for 900 employees.</p>",
        {"ADP": USED},
    ),
    (
        "ERP Analyst",
        "<p>Support Infor SyteLine users and our upcoming upgrade to CloudSuite.</p>",
        {"Infor": USED},
    ),
    (
        "Restaurant Bookkeeper",
        "<p>Restaurant365 knowledge required, R365 certified a bonus.</p>",
        {"Restaurant365": ASKED},
    ),
    (
        "Security Operations Lead",
        "<p>Our team runs a Splunk ES deployment and we are evaluating Chronicle, the "
        "Google SIEM.</p>",
        {"Splunk": USED, "Google SecOps (Chronicle)": USED},
    ),
    (
        "SOC Engineer",
        "<ul><li>Experience migrating from ArcSight to Sentinel in Azure</li></ul>",
        {"ArcSight": ASKED, "Microsoft Sentinel": ASKED},
    ),
    (
        "Cyber Analyst",
        "<p>Qualifications</p><p>\u2022 Working knowledge of SIEM (Splunk/QRadar/LogRhythm)</p>",
        {"Splunk": OPTION, "IBM QRadar": OPTION, "LogRhythm": OPTION},
    ),
    (
        "IT Director",
        "<p>You will oversee our MSSP and own the CrowdStrike contract.</p>",
        {"Outside monitoring service, provider not named": USED, "CrowdStrike Falcon": USED},
    ),
    (
        "Endpoint Engineer",
        "<h3>What You Will Do</h3><ul><li><p>Package apps with Jamf Pro and Intune</p></li></ul>",
        {"Jamf": USED, "Microsoft Intune": USED},
    ),
    (
        "Patient Access Rep",
        "<p>Experience using Epic is highly preferred. You will greet patients at the clinic.</p>",
        {"Epic": ASKED},
    ),
    (
        "Physical Therapist",
        "<p>WebPT documentation. New grads welcome.</p>",
        {"WebPT": NAMED},
    ),
    (
        "Revenue Cycle Analyst",
        "<p>The hospital went live on Cerner in May. Epic journey ahead!</p>",
        {"Oracle Health (Cerner)": NAMED},
    ),
    (
        "Hotel General Manager",
        "<p>Familiarity with property systems (OPERA PMS, Cloudbeds, SynXis).</p>",
        {"Oracle OPERA": OPTION, "Cloudbeds": OPTION, "SynXis": OPTION},
    ),
    (
        "Corporate Accountant",
        "<p>Hotel management company. Must know M3.</p><p>Reconcile accounts for 12 hotels.</p>",
        {"M3": ASKED},
    ),
    (
        "Shop Scheduler",
        "<p>We are implementing E2 as our ERP in the machine shop.</p>",
        {"E2 Shop System": USED},
    ),
    (
        "Warehouse Lead",
        "<p>Scan parts into NetSuite.</p>",
        {"Oracle NetSuite": NAMED},
    ),
    (
        "Assistant Property Manager",
        "<h3>Requirements</h3><p>Two years in leasing</p><p>RealPage OneSite</p>",
        {"RealPage": ASKED},
    ),
    (
        "Fabricator",
        "<p>Read shop drawings made in Cabinet Vision.</p>",
        {"Cabinet Vision": NAMED},
    ),
    (
        "Estimator",
        "<p>Prepare takeoffs in Bluebeam Revu and bids with HeavyBid.</p>",
        {"Bluebeam": USED, "HCSS": USED},
    ),
    (
        "Facilities Coordinator",
        "<p>Dispatch vendors through Corrigo, our work order system.</p>",
        {"Corrigo": USED},
    ),
    (
        "Vulnerability Analyst",
        "<p>Run Nessus scans, then track fixes in ServiceNow.</p>",
        {"Tenable Nessus": USED, "ServiceNow": USED},
    ),
    (
        "Marketing Lead",
        "<p>Sage green branding, a clever duo, and an epic launch. Panther mascot. Docket "
        "of events.</p>",
        {},
    ),
    (
        "Data Center Tech",
        "<p>Prometheus was a titan. We store sentry boxes and check point barriers for "
        "security.</p>",
        {},
    ),
    (
        "Payroll Admin",
        "<p>Our payroll provider is Paycom.</p>",
        {"Paycom": USED},
    ),
    (
        "Senior SOC Analyst (Remote)",
        "<p>About Larkmoor Health</p><p>Larkmoor Health is a 9-hospital system. We care for"
        " 400,000 patients a year.</p><p><strong>What you'll "
        "do</strong></p><ul><li>Investigate incidents escalated by our MDR "
        "partner</li><li>Build dashboards and correlation searches in Splunk "
        "ES</li><li>Work closely with the Epic team on access "
        "reviews</li></ul><p><strong>What you bring</strong></p><ul><li>3+ years in a "
        "SOC</li><li>Experience with at least one SIEM (Splunk, Sentinel, or "
        "QRadar)</li><li>Working knowledge of EDR tooling, e.g. CrowdStrike or Defender for"
        " Endpoint</li><li>Security+ or Splunk certification a "
        "plus</li></ul><p><strong>Benefits</strong></p><ul><li>401(k), PTO and Epic-size "
        "snacks</li></ul>",
        {
            "Splunk": USED,
            "Epic": USED,
            "Outside monitoring service, provider not named": USED,
            "Microsoft Sentinel": OPTION,
            "IBM QRadar": OPTION,
            "CrowdStrike Falcon": OPTION,
            "Microsoft Defender": OPTION,
        },
    ),
    (
        "Accounts Payable Specialist",
        "<div>Fernhollow Hospitality runs 22 select-service "
        "hotels.</div><div><br></div><div><b>Responsibilities:</b></div><div>&bull; Code "
        "invoices and upload them to BirchStreet</div><div>&bull; Match statements in "
        "M3</div><div><br></div><div><b>Qualifications:</b></div><div>&bull; 2 years of AP "
        "work</div><div>&bull; M3, Sage or QuickBooks a plus</div>",
        {"Birchstreet": USED, "M3": USED, "Sage": OPTION, "QuickBooks": OPTION},
    ),
    (
        "Implementation Manager",
        "<p>Help customers move from spreadsheets to our product. Our platform connects to "
        "Salesforce, NetSuite and QuickBooks.</p>",
        {"Oracle NetSuite": NAMED, "QuickBooks": NAMED},
    ),
    (
        "ICU RN - Nights",
        "<p>Sign-on bonus! Epic charting. BLS required. Hospital setting.</p>",
        {"Epic": NAMED},
    ),
    (
        "Security Sales Executive",
        "<p>Sell against Splunk, QRadar and Exabeam in the enterprise SIEM market.</p>",
        {"Splunk": NAMED, "IBM QRadar": NAMED, "Exabeam": NAMED},
    ),
    (
        "CNC Machinist",
        "<ul><li>Set up 5-axis mills</li><li>Clock on and off jobs in E2</li><li>Read "
        "GD&amp;T</li></ul>",
        {"E2 Shop System": NAMED},
    ),
    (
        "Drafter",
        "<ul><li>AutoCAD and Microvellum required</li><li>Cabinet Vision helpful but not "
        "required</li></ul>",
        {"Microvellum": ASKED, "Cabinet Vision": ASKED},
    ),
    (
        "DevSecOps Engineer",
        "<p>Tech stack: AWS, Terraform, Wiz, Snyk, Datadog.</p>",
        {"Wiz": USED, "Snyk": USED, "Datadog": USED},
    ),
    (
        "Marketing Analyst",
        "<p>We track campaigns, square the circle, and toast every launch. Benefits run "
        "through Gusto.</p><p>You will track KPIs in our software.</p>",
        {},
    ),
    (
        "Office Coordinator",
        "<p>Answer phones, enter time in ADP, and order lunch.</p>",
        {"ADP": NAMED},
    ),
    (
        "Revenue Manager",
        "<p>Our hotels are on Opera and will move to Mews next spring.</p>",
        {"Oracle OPERA": USED, "Mews": USED},
    ),
    (
        "Regional Property Manager",
        "<p>You must be comfortable in Yardi Voyager. Knowledge of the Fair Housing Act.</p>",
        {"Yardi": ASKED},
    ),
    (
        "Clinical Informatics Specialist",
        "<p>Support go-live of Oracle Health at our hospital, retiring Allscripts.</p>",
        {"Oracle Health (Cerner)": USED, "Veradigm (Allscripts)": USED},
    ),
    (
        "Patient Service Rep",
        "<p>Enter demographics in Epic. Our clinic is open Saturdays.</p>",
        {"Epic": USED},
    ),
    (
        "Security Engineer III",
        "<p>Your toolbox: Splunk, Tines, Okta, Wiz.</p><p>Cloud security matters here.</p>",
        {"Splunk": NAMED, "Okta": NAMED, "Tines": NAMED, "Wiz": NAMED},
    ),
    (
        "SOC Manager",
        "<ul><li>Hands-on experience running a SOC on Google Chronicle or Microsoft "
        "Sentinel</li><li>Vendor management of Arctic Wolf</li></ul>",
        {"Google SecOps (Chronicle)": OPTION, "Microsoft Sentinel": OPTION, "Arctic Wolf": NAMED},
    ),
    (
        "Hotel Bookkeeper",
        "<p>Our hotels run on M3 for accounting and Cloudbeds at the front desk.</p>",
        {"M3": USED, "Cloudbeds": USED},
    ),
    (
        "Tool and Die Maker",
        "<p>We're a 30 person job shop. Our quoting runs through Paperless Parts and our "
        "ERP is JobBOSS.</p>",
        {"Paperless Parts": USED, "JobBOSS": USED},
    ),
    (
        "Cabinet Engineer",
        "<h3>Must haves</h3><ul><li>Mozaik or Cabinet Vision, two years</li></ul>",
        {"Mozaik": OPTION, "Cabinet Vision": OPTION},
    ),
    (
        "HVAC Service Manager",
        "<p>ServiceTitan experience strongly preferred. We're a family business.</p>",
        {"ServiceTitan": ASKED},
    ),
    (
        "Restoration Tech",
        "<p>Upload job photos to Procore from the field.</p>",
        {"Procore": USED},
    ),
    (
        "Systems Administrator",
        "<h3>Day to day</h3><ul><li>Patching with Ivanti and SCCM</li><li>EDR alerts from "
        "SentinelOne</li></ul>",
        {"Ivanti": USED, "Microsoft Configuration Manager": USED, "SentinelOne": USED},
    ),
    (
        "Data Analyst",
        "<p>Not only Looker but also Datadog dashboards are yours.</p>",
        {"Datadog": NAMED},
    ),
    (
        "Finance Analyst",
        "<p>We are mid-way through a NetSuite to Workday conversion and need accounting "
        "talent.</p>",
        {"Oracle NetSuite": NAMED, "Workday": NAMED},
    ),
    (
        "Night Nurse",
        "<p>No Meditech experience? No problem.</p>",
        {"MEDITECH": NAMED},
    ),
    (
        "Vacation Rental Manager",
        "<p>Manage rates and listings in Guesty and Airbnb.</p>",
        {"Guesty": USED},
    ),
    (
        "Landscaper",
        "<p>Nets and pool docks. Clover lawns. Chronicle your work with photos.</p>",
        {},
    ),
]

# Sentences on their own, with what each one shows about the products it names.
BUYING = ("SAP", "Oracle ERP", "SAP Ariba")
RIVALS = {"Splunk": NAMED, "Datadog": NAMED}
SENTENCES: list[tuple[str, dict[str, str]]] = [
    ("Join our hospital. We use Epic at every bedside.", {"Epic": USED}),
    ("Our hospital runs on Epic.", {"Epic": USED}),
    ("Our hotels use Opera.", {"Oracle OPERA": USED}),
    ("We use E2 at our machine shop.", {"E2 Shop System": USED}),
    ("We use Track for our vacation rentals.", {"Track": USED}),
    ("We use Sentinel for alerting.", {"Microsoft Sentinel": USED}),
    ("We use Duo.", {"Duo": USED}),
    ("We use Sage at our firm.", {"Sage": USED}),
    ("Write rules in Chronicle.", {"Google SecOps (Chronicle)": USED}),
    ("We use Wiz.", {"Wiz": USED}),
    ("We use Toast.", {"Toast": USED}),
    ("We use Wiz, Duo and Toast.", {"Wiz": USED, "Duo": USED, "Toast": USED}),
    ("We use Opera and M3 at our hotel.", {"Oracle OPERA": USED, "M3": USED}),
    ("Our platform is used by Okta and Cloudflare.", {"Okta": NAMED, "Cloudflare": NAMED}),
    ("DUTIES: Process supplier invoices in Oracle.", {"Oracle ERP": USED}),
    ("Experience with Oracle Fusion Cloud Financials.", {"Oracle ERP": ASKED}),
    ("Experience with procurement systems (SAP, Oracle, Ariba).", dict.fromkeys(BUYING, OPTION)),
    ("DUTIES: Maintain employee files in Workday.", {"Workday": USED}),
    ("DUTIES: Support SAP SuccessFactors Employee Central.", {"SAP SuccessFactors": USED}),
    ("DUTIES: Run payroll in PeopleSoft.", {"PeopleSoft": USED}),
    ("Secrets management with Vault and Terraform experience.", {"HashiCorp Vault": ASKED}),
    ("Experience with a GRC tool, preferably Archer.", {"RSA Archer": ASKED}),
    ("DUTIES: Build security automation in Tines.", {"Tines": USED}),
    (
        "Our stack includes Kubernetes, Kibana, Prometheus and Grafana.",
        {"Elasticsearch": USED, "Prometheus": USED, "Grafana": USED},
    ),
    ("Our billing processes span Salesforce, NetSuite and Slack.", {"Oracle NetSuite": USED}),
    ("DUTIES: Manage the transition out of Coupa.", {"Coupa": USED}),
    ("Experience, not limited to NetSuite, is a plus.", {"Oracle NetSuite": ASKED}),
    ("DUTIES: Store data in tools other than Splunk.", {"Splunk": NAMED}),
    ("DUTIES: Review sign-in with Okta-style providers.", {"Okta": NAMED}),
    ("DUTIES: Win deals selling against tools like Splunk and Datadog.", RIVALS),
    ("DUTIES: Map the competitive landscape, including Splunk and Datadog.", RIVALS),
    ("Worked at high-growth companies (Brex, Ramp).", {"Brex": NAMED}),
    ("Experience at large orgs (ex: Brex, Stripe).", {"Brex": NAMED}),
    (
        "DUTIES: Integrate with accounting platforms such as NetSuite and Sage Intacct.",
        {"Oracle NetSuite": NAMED, "Sage Intacct": NAMED},
    ),
    (
        "DUTIES: Run scans. Tools may include Snyk and Semgrep.",
        {"Snyk": OPTION, "Semgrep": OPTION},
    ),
    (
        "DUTIES: Administer NetSuite and related systems such as billing tools.",
        {"Oracle NetSuite": USED},
    ),
    ("DUTIES: Update NetSuite and meet the reporting requirements.", {"Oracle NetSuite": USED}),
    (
        "Our platform is trusted by security teams at Ramp, Vanta and Snyk.",
        {"Vanta": NAMED, "Snyk": NAMED},
    ),
    ("Our investors include CrowdStrike and Okta.", {"CrowdStrike Falcon": NAMED, "Okta": NAMED}),
    ("Our founders built products at Datadog and Okta.", {"Datadog": NAMED, "Okta": NAMED}),
    (
        "Our team includes former leaders from Splunk, CrowdStrike and Palo Alto Networks.",
        {"Splunk": NAMED, "CrowdStrike Falcon": NAMED},
    ),
    ("Our CEO previously led sales at Datadog.", {"Datadog": NAMED}),
    ("Our product integrates with Okta and ServiceNow.", {"Okta": NAMED, "ServiceNow": NAMED}),
    (
        "Build integrations with Epic and Cerner so that our hospital customers can share data.",
        {"Epic": NAMED, "Oracle Health (Cerner)": NAMED},
    ),
    (
        "Manage our partnership with CrowdStrike and Okta.",
        {"CrowdStrike Falcon": NAMED, "Okta": NAMED},
    ),
    ("DUTIES: Sell against Splunk in enterprise deals.", {"Splunk": NAMED}),
    ("We compete with Splunk and Datadog.", {"Splunk": NAMED, "Datadog": NAMED}),
    ("DUTIES: Sell Splunk to banks.", {"Splunk": NAMED}),
    ("Okta is our customer.", {"Okta": NAMED}),
    ("Dashboards used by our team are built in Splunk.", {"Splunk": USED}),
    ("Build dashboards used by our team in Splunk.", {"Splunk": USED}),
    ("Prepare investor reports in Yardi.", {"Yardi": USED}),
    ("Partner with Epic analysts to improve our hospital workflows.", {"Epic": NAMED}),
    ("Help customers migrate from Splunk to our platform.", {"Splunk": NAMED}),
    ("DUTIES: Help customers migrate from Datadog to our platform.", {"Datadog": NAMED}),
    ("We manage Splunk for our customers.", {"Splunk": NAMED}),
    ("We manage Splunk and Okta for our clients.", {"Splunk": NAMED, "Okta": NAMED}),
    ("Support customers who use QuickBooks and Xero.", {"QuickBooks": NAMED, "Xero": NAMED}),
    ("We use NetSuite to bill orders for our customers.", {"Oracle NetSuite": USED}),
    ("Add new customers to QuickBooks and send invoices.", {"QuickBooks": NAMED}),
    ("Schedule customers in ServiceTitan.", {"ServiceTitan": USED}),
    ("Convert estimates to invoices in QuickBooks.", {"QuickBooks": USED}),
    ("Convert estimates to QuickBooks invoices.", {"QuickBooks": USED}),
    ("Convert leads to booked jobs in ServiceTitan.", {"ServiceTitan": USED}),
    ("Move loads to drivers using Samsara.", {"Samsara": USED}),
    ("Move files to Procore.", {"Procore": USED}),
    ("Move guests to new rooms in Opera Cloud.", {"Oracle OPERA": USED}),
    ("Replace broken Samsara units in trucks.", {"Samsara": USED}),
    ("Retire old laptops from Jamf and Intune.", {"Jamf": USED, "Microsoft Intune": USED}),
    ("Migrate our dashboards from Splunk to Datadog.", {"Splunk": USED, "Datadog": USED}),
    ("We are retiring our legacy Splunk platform.", {"Splunk": USED}),
    (
        "Lead the replacement of our old Splunk and QRadar tools with Exabeam.",
        {"Splunk": USED, "IBM QRadar": USED, "Exabeam": USED},
    ),
    (
        "Our hospital uses Epic, and experience with Cerner is a plus.",
        {"Epic": USED, "Oracle Health (Cerner)": ASKED},
    ),
    (
        "Our hospital uses Epic; Cerner experience is a plus.",
        {"Epic": USED, "Oracle Health (Cerner)": ASKED},
    ),
    (
        "Our hospital uses Epic, Cerner experience is a plus.",
        {"Epic": USED, "Oracle Health (Cerner)": ASKED},
    ),
    ("We use Splunk; knowledge of QRadar is a plus.", {"Splunk": USED, "IBM QRadar": ASKED}),
    ("We use Slack, and experience with Splunk is a plus.", {"Splunk": ASKED}),
    ("Our team uses GitHub; exposure to Datadog is nice to have.", {"Datadog": ASKED}),
    ("We operate 12 stores and require QuickBooks experience.", {"QuickBooks": ASKED}),
    ("We use Splunk and Okta, so experience with both is a plus.", {"Splunk": USED, "Okta": USED}),
    ("Epic experience preferred but not required. Hospital setting.", {"Epic": ASKED}),
    ("Splunk experience is a plus but not required.", {"Splunk": ASKED}),
    ("Experience with PointClickCare is helpful but not required.", {"PointClickCare": ASKED}),
    ("PointClickCare is helpful but not needed.", {"PointClickCare": ASKED}),
    ("Splunk experience is not required but is a plus.", {"Splunk": ASKED}),
    ("NetSuite experience preferred, not required.", {"Oracle NetSuite": ASKED}),
    ("Splunk experience is not required.", {"Splunk": NAMED}),
    ("Our clinic uses Athena for charting.", {"athenahealth": USED}),
    ("We ship logs to ELK.", {"Elastic": USED}),
    ("We use Quickbook daily.", {"QuickBooks": USED}),
    ("We run S4HANA and S/4 HANA.", {"SAP": USED}),
    ("Experience with D365 or MS Dynamics.", {"Microsoft Dynamics": OPTION}),
    ("We use Square and Clover registers.", {"Square": USED, "Clover": USED}),
    ("Toast experience is a plus. We run a busy POS.", {"Toast": ASKED}),
    ("We rely on Sage at our firm.", {"Sage": USED}),
    ("Our stack includes Splunk, Okta and Wiz.", {"Splunk": USED, "Okta": USED, "Wiz": USED}),
    ("Our platform helps teams at companies like Okta and Snyk.", {"Okta": NAMED, "Snyk": NAMED}),
    ("Okta and Datadog trust us to protect their data.", {"Okta": NAMED, "Datadog": NAMED}),
    ("We are looking at Splunk dashboards all day.", {"Splunk": NAMED}),
    ("Arctic Wolf is our security partner.", {"Arctic Wolf": USED}),
    ("Okta is our identity provider.", {"Okta": USED}),
    ("Support our internal customers with Okta issues.", {"Okta": USED}),
    ("Integrate our HR system with Okta.", {"Okta": USED}),
    ("We use Node.js, Terraform and Splunk.", {"Splunk": USED}),
    ("DUTIES: Apply cash in NetSuite each week.", {"Oracle NetSuite": USED}),
    (
        "DUTIES: You will work across tools such as NetSuite, Coupa and Zendesk.",
        {"Oracle NetSuite": USED, "Coupa": USED, "Zendesk": USED},
    ),
    (
        "DUTIES: Support company tools such as Okta, Slack and Jamf.",
        {"Okta": USED, "Jamf": USED},
    ),
    (
        "DUTIES: Support company tools such as Okta, Jamf or similar.",
        {"Okta": OPTION, "Jamf": OPTION},
    ),
    (
        "We look after core applications like Workday, Greenhouse and Cornerstone.",
        {"Workday": USED},
    ),
    ("Worked at a software company, such as Datadog or Okta.", {"Datadog": NAMED, "Okta": NAMED}),
    ("Background at a leading startup such as Brex or Datadog.", {"Brex": NAMED, "Datadog": NAMED}),
    ("DUTIES: Integrate our data platform with NetSuite.", {"Oracle NetSuite": NAMED}),
    (
        "DUTIES: Build integrations with third-party accounting tools such as QuickBooks and Xero.",
        {"QuickBooks": NAMED, "Xero": NAMED},
    ),
    (
        "Experience with spend platforms (Coupa, Brex, Navan).",
        {"Coupa": OPTION, "Brex": OPTION, "Navan": OPTION},
    ),
    ("Experience with company systems (NetSuite, Salesforce, Slack).", {"Oracle NetSuite": ASKED}),
    ("Experience with NetSuite; a degree or equivalent.", {"Oracle NetSuite": ASKED}),
    ("NetSuite experience in a similar role.", {"Oracle NetSuite": ASKED}),
    ("Experience with NetSuite or equivalent.", {"Oracle NetSuite": OPTION}),
    ("DUTIES: Manage Macs with Iru.", {"Kandji": USED}),
    ("DUTIES: Manage single sign-on in Entra.", {"Microsoft Entra ID": USED}),
    ("DUTIES: Route purchase requests through Zip and Coupa.", {"Zip": USED, "Coupa": USED}),
    ("Experience with procurement tools such as Zip or Coupa.", {"Zip": OPTION, "Coupa": OPTION}),
    ("We use ZipHQ.", {"Zip": USED}),
    ("We use Navan for travel and expenses.", {"Navan": USED}),
    ("DUTIES: Review expense reports in Expensify.", {"Expensify": USED}),
    ("DUTIES: Maintain employee records in Rippling.", {"Rippling": USED}),
    ("DUTIES: Keep HR files current in Bamboo HR.", {"BambooHR": USED}),
    ("DUTIES: Build the forecast in Anaplan.", {"Anaplan": USED}),
    (
        "Experience with OneStream or Oracle Hyperion for financial close.",
        {"OneStream": OPTION, "Oracle Hyperion": OPTION},
    ),
    ("DUTIES: Pay suppliers in Tipalti.", {"Tipalti": USED}),
    ("DUTIES: Track contract requests in Ironclad and DocuSign.", {"Ironclad": USED}),
    ("DUTIES: Manage remote access with Prisma Access.", {"Prisma Access": USED}),
    ("DUTIES: Pay supplier invoices in Ramp.", {"Ramp": USED}),
    ("DUTIES: Deploy software with SCCM.", {"Microsoft Configuration Manager": USED}),
    (
        "Experience with Seven Rooms, Open Table or similar.",
        {"SevenRooms": OPTION, "OpenTable": OPTION},
    ),
    ("DUTIES: Manage reservations in RESY and SevenRooms.", {"Resy": USED, "SevenRooms": USED}),
    ("DUTIES: Fix online ordering menus in Olo.", {"Olo": USED}),
    ("DUTIES: Count stock in CrunchTime.", {"Crunchtime": USED}),
    (
        "Familiarity with reservation platforms (OpenTable, Tock, or similar).",
        {"OpenTable": OPTION, "Tock": OPTION},
    ),
    ("DUTIES: Enter group bookings in Delphi for our hotel.", {"Delphi": USED}),
    ("Our hotel uses Actabl.", {"Actabl": USED}),
    ("Knowledge of Yardi or MRI preferred.", {"Yardi": OPTION, "MRI Software": OPTION}),
    ("DUTIES: Enter each lease in MRI.", {"MRI Software": USED}),
    ("Financial modeling skills in Excel and Argus.", {"Argus": ASKED}),
    ("DUTIES: Update the project schedule in Primavera.", {"Primavera P6": USED}),
    ("Our dispatchers book each load in McLeod.", {"McLeod": USED}),
    ("DUTIES: Dispatch trucks in TMW.", {"TMW": USED}),
    ("DUTIES: Review dash cam events in Motive with our drivers and fleet.", {"Motive": USED}),
    ("DUTIES: Close repair orders in Fullbay and Fleetio.", {"Fullbay": USED, "Fleetio": USED}),
    ("DUTIES: Set up jobs in JobBOSS\u00b2 for the shop.", {"JobBOSS": USED}),
    ("DUTIES: Record downtime and OEE in Redzone.", {"Redzone": USED}),
    ("DUTIES: Complete line checks in SafetyChain.", {"SafetyChain": USED}),
    ("DUTIES: Receive raw materials into M3.", {"Infor": USED}),
    (
        "We track work across QuickBooks, ION and Ramp.",
        {"QuickBooks": USED, "ION": USED, "Ramp": USED},
    ),
    ("Experience with J. D. Edwards or Yardi.", {"JD Edwards": OPTION, "Yardi": OPTION}),
    ("DUTIES: Translate manuals in Phrase and XTM.", {"Phrase": USED, "XTM": USED}),
    ("Good command of CAT tools, e.g. SDL Studio and memoQ.", {"Trados": OPTION, "memoQ": OPTION}),
    (
        "DUTIES: Edit texts inside a client's translation setup (XTM/Phrase).",
        {"XTM": NAMED, "Phrase": NAMED},
    ),
    (
        "DUTIES: Translate leaflets with client-supplied XTM and Phrase seats.",
        {"XTM": NAMED, "Phrase": NAMED},
    ),
    ("Each client supplies an XTM seat for translation work.", {"XTM": NAMED}),
    (
        "Guide customers in connecting Fernlight to accounting tools (e.g., QuickBooks, Xero).",
        {"QuickBooks": NAMED, "Xero": NAMED},
    ),
    ("DUTIES: Support partner programs (hotels, airlines, OpenTable).", {"OpenTable": NAMED}),
    (
        "DUTIES: Move us off other ERPs (Epicor, Infor and others).",
        {"Epicor": OPTION, "Infor": OPTION},
    ),
    ("DUTIES: Work with finance, IT and others in NetSuite.", {"Oracle NetSuite": USED}),
    ("Experience connecting Salesforce to NetSuite.", {"Oracle NetSuite": ASKED}),
    ("Hold a CDL Class A. Use Samsara daily.", {"Samsara": USED}),
    (
        "DUTIES: Finish any required forms, then review them in ServiceTitan.",
        {"ServiceTitan": USED},
    ),
    (
        "DUTIES: Review Procore photos and ensure required drawings match the bill.",
        {"Procore": USED},
    ),
    ("DUTIES: Record supplier certificates and pallets in SAP.", {"SAP": USED}),
    ("Certified in ServiceNow.", {"ServiceNow": ASKED}),
    ("Yardi certification required.", {"Yardi": ASKED}),
    ("DUTIES: File photos in the company's apps, such as ServiceTitan.", {"ServiceTitan": USED}),
    ("Time spent in QuickBooks is great but not required.", {"QuickBooks": ASKED}),
    ("Familiarity with SAP is an asset.", {"SAP": ASKED}),
    ("Accurate records: Maintain service history in ServiceTitan.", {"ServiceTitan": USED}),
    ("This job maintains price lists in NetSuite.", {"Oracle NetSuite": USED}),
    (
        "Payroll records at Bramblewick sit across Workday, a shared drive and years of paper.",
        {"Workday": USED},
    ),
    (
        "Our stack includes Python, Terraform and Datadog, or equivalent experience.",
        {"Datadog": USED},
    ),
    ("DUTIES: Serve as our subject matter expert for Apaleo.", {"Apaleo": USED}),
    ("The restaurant uses Resy.", {"Resy": USED}),
    ("Own plans built in tools such as Oracle Hyperion.", {"Oracle Hyperion": OPTION}),
    (
        "This group helps finance by running and maintaining key applications, including Kyriba, "
        "Coupa and many more.",
        {"Kyriba": USED, "Coupa": USED},
    ),
    ("Experience with Salesforce, Ironclad and Slack.", {"Ironclad": ASKED}),
    (
        "Experience with NetSuite, Expensify and BambooHR.",
        {"Oracle NetSuite": ASKED, "Expensify": ASKED, "BambooHR": ASKED},
    ),
    (
        "Experience with Expensify, Navan, Concur.",
        {"Expensify": OPTION, "Navan": OPTION, "Concur": OPTION},
    ),
    ("Experience with programs like NetSuite.", {"Oracle NetSuite": OPTION}),
    ("Experience with AuditBoard/other audit apps.", {"AuditBoard": OPTION}),
    ("Experience with T&E tools (Concur or similar).", {"Concur": OPTION}),
    ("Experience with cloud-based travel tools such as Navan.", {"Navan": OPTION}),
    ("Brex, Navan and Jira experience preferred.", {"Brex": ASKED, "Navan": ASKED}),
    (
        "Experience with FP&A systems such as Pigment, Adaptive or Anaplan.",
        {"Pigment": OPTION, "Workday Adaptive Planning": OPTION, "Anaplan": OPTION},
    ),
    ("DUTIES: Build the budget in Adaptive Planning.", {"Workday Adaptive Planning": USED}),
    ("Our team reports on spend with planning tools, e.g. Oracle Essbase.", {}),
    ("DUTIES: Log downtime in Redzone.", {"Redzone": USED}),
    ("DUTIES: Localize app text with Phrase.", {"Phrase": USED}),
    ("DUTIES: Ring up guests on the Toast POS.", {"Toast": USED}),
    ("Own the Ramp and Brex card programs for finance.", {"Ramp": USED, "Brex": USED}),
    (
        "DUTIES: Plan links from Fernlight to customer ERP systems (e.g., Acumatica, NetSuite).",
        {"Acumatica": NAMED, "Oracle NetSuite": NAMED},
    ),
    ("DUTIES: Answer tickets in our customer support systems, like Zendesk.", {"Zendesk": USED}),
    (
        "DUTIES: Work across EHR integrations (Epic, Cerner) in Fernlight.",
        {"Epic": NAMED, "Oracle Health (Cerner)": NAMED},
    ),
]

# The heading over a line says what the line means. "|" parts the heading from the line.
UNDER_HEADINGS: list[tuple[str, dict[str, str]]] = [
    ("Create a welcoming experience|Answer requests through Freshservice.", {"Freshservice": USED}),
    ("Support experience|Answer requests through Freshservice.", {"Freshservice": ASKED}),
    ("About you|Splunk and Python.", {"Splunk": ASKED}),
    ("What will make you stand out|Splunk and Python.", {"Splunk": ASKED}),
    ("What you'll need|Splunk and Python.", {"Splunk": ASKED}),
    ("What you'll own|Splunk and Python.", {"Splunk": USED}),
    ("Have a technical background|Splunk and Python.", {"Splunk": ASKED}),
    ("Guest Experience and Tours|Respond to reviews in Entrata.", {"Entrata": USED}),
    ("Member Care & Tenant Experience|Write leases in Entrata.", {"Entrata": USED}),
    ("Key Tools and Systems|Entrata (leases)", {"Entrata": USED}),
    ("Software to use|QuickBooks", {"QuickBooks": USED}),
]

# Everyday words, company names and places that must not count as the product with that name.
EVERYDAY: list[tuple[str, str]] = [
    ("Microsoft Sentinel", "The Orlando Sentinel uses Microsoft Office."),
    ("Microsoft Sentinel", "Write for the Valley Sentinel on SIEM vendors."),
    ("Microsoft Sentinel", "Repair Sentinel missile parts with SIEM training."),
    ("Microsoft Sentinel", "Meet our Sentinel at the gate."),
    ("Elastic", "Sew the Elastic waistband."),
    ("Elastic", "Set up Elastic Load Balancing and logging."),
    ("Google SecOps (Chronicle)", "The San Francisco Chronicle works with Google on news."),
    ("Google SecOps (Chronicle)", "Read the Harbor Chronicle for SIEM news."),
    ("Google SecOps (Chronicle)", "A Chronicle of SIEM history."),
    ("Google SecOps (Chronicle)", "Our Chronicle is printed weekly."),
    ("Devo", "Play Devo at the party."),
    ("Panther", "Feed the Panther at noon."),
    ("Tines", "Bend the Tines of each fork."),
    ("HashiCorp Vault", "Experience with Vault CRM is a plus."),
    ("HashiCorp Vault", "Experience at a Vault 50 law firm."),
    ("RSA Archer", "Experience with Archer aircraft."),
    ("Oracle ERP", "Experience with Oracle, MySQL and SQL Server databases."),
    ("Oracle Health (Cerner)", "Rencontrer les patients pour comprendre et cerner leurs besoins."),
    ("SAP", "You hold an SAP clearance and know SCI rules."),
    ("SAP", "Conduct SAP security briefings and submit investigative requests."),
    ("athenahealth", "Our data platform uses Athena, Glue, Redshift and Spark."),
    ("Track", "Proven Track Record in vacation rentals."),
    ("Track", "Reporting: Track vacation rentals each week."),
    ("Ramp", "Accounting: Ramp new suppliers quickly."),
    ("Sentry", "Ship parts for Sentry aircraft and manage exceptions."),
    ("Cisco security", "The Firepower of the older ship."),
    ("Torq", "Hold the Torq bar."),
    ("Swimlane", "Clean the Swimlane before noon."),
    ("Black Duck", "Eat at the Black Duck pub."),
    ("Wiz", "Meet the Wiz of Main Street."),
    ("Orca Security", "Spot an Orca from the boat."),
    ("Upwind", "Sail Upwind with guests."),
    ("Duo", "Sing in a Duo on Friday."),
    ("Palo Alto firewalls", "Live near Palo Alto and bike in."),
    ("Palo Alto firewalls", "Fix the VPN at our Palo Alto office."),
    ("Check Point", "Stand at the Check Point by the gate."),
    ("Prometheus", "Paint a statue of Prometheus."),
    ("Honeycomb", "Sell Honeycomb at the market."),
    ("Sentry", "The Sentry on duty logs each visitor."),
    ("ServiceNow", "Church Service Now at ten."),
    ("Epic", "Play Epic music for hospital visitors."),
    ("Epic", "Lead an Epic team of software builders."),
    ("Epic", "Bring Epic Games software to hospital wards."),
    ("athenahealth", "Greet Athena at the clinic door."),
    ("athenahealth", "Query sales in Athena with billing software."),
    ("athenahealth", "Query clinic billing data in AWS Athena."),
    ("NextGen", "Bring NextGen thinking to the clinic."),
    ("NextGen", "Coach the NextGen team of software builders."),
    ("Valant", "Drive with Valant to the show."),
    ("Nextech", "Visit the Nextech arena."),
    ("Sage", "Plant Sage in the garden."),
    ("Sage", "Sage Counseling needs a bookkeeper with accounting experience."),
    ("Sage", "Handle payroll at Sage Hill."),
    ("Ramp", "Load the Ramp at noon."),
    ("Ramp", "Ramp new AP hires quickly and own payroll."),
    ("Ramp", "Help us Ramp Up payroll."),
    ("Concur", "Always Concur with the chef."),
    ("Concur", "Concur with department heads on month-end accounting."),
    ("BlackLine", "Paint a BlackLine on the road."),
    ("Workday", "Enjoy a short Workday on Friday."),
    ("ADP", "Bring the ADP folder."),
    ("Gusto", "Serve food with Gusto."),
    ("SAP", "File travel costs in SAP Concur."),
    ("Plex", "Watch films on Plex at home."),
    ("Fishbowl", "Clean the Fishbowl on Monday."),
    ("E2 Shop System", "Hold an E2 grade and build software."),
    ("E2 Shop System", "Park a truck in bay E2 near the CNC machines."),
    ("E2 Shop System", "File an E2 visa for a machinist with ERP skills."),
    ("Global Shop Solutions", "Visit the Global Shop at the airport."),
    ("Global Shop Solutions", "Walk the Global Shop Floor with the ERP lead."),
    ("Mozaik", "Lay a Mozaik of stones."),
    ("M3", "Drive an M3 to the hotel."),
    ("M3", "Get a laptop with an M3 for accounting."),
    ("M3", "Get an M3 chip laptop for hotel accounting."),
    ("Oracle OPERA", "Sing Opera for hotel visitors."),
    ("Oracle OPERA", "Sing Opera with experience."),
    ("Oracle OPERA", "Hotel near the Opera House with reservations."),
    ("Mews", "The hotel is on Kensington Mews and you will manage check-ins and reservations."),
    ("Mews", "The Mews behind the hotel is quiet."),
    ("Mews", "Paint the Mews and use new software."),
    ("Rent Manager", "Our Rent Manager sits upstairs."),
    ("Track", "Run on the Track behind our cabins."),
    ("Track", "Coach at the Track with software knowledge."),
    ("Track", "Track late vacation guests in our PMS."),
    ("Jobber", "Sell to a Jobber in town."),
    ("UpKeep", "Do daily UpKeep on the lawn."),
    ("UpKeep", "Lead UpKeep of tools and preventive work."),
    ("IBM Maximo", "Contact Maximo Rivera in the office."),
    ("Granot", "Call Granot in the office."),
    ("Docket", "Read the Docket at the dumpster yard."),
    ("Docket", "Manage the court Docket and use the case software."),
    ("AMCS", "Study at AMCS in the fall."),
    ("TRUX", "Meet TRUX on stage."),
    ("RollMaster", "Drive the RollMaster on the lawn."),
    ("Toast", "Make French Toast each morning."),
    ("Toast", "Toast guests while you run the register."),
    ("Aloha", "Bring Aloha to every table."),
    ("Aloha", "Guests love Aloha shirts at our store register."),
    ("Square", "Dance in a Square with friends."),
    ("Square", "Work the POS register at our Union Square store."),
    ("Square", "Clean 900 Square Feet around the register."),
    ("Clover", "Cut the Clover on the lawn."),
    ("SpotOn", "Give SpotOn advice."),
    ("Microsoft Entra ID", "Entra a far parte del nostro team di sicurezza."),
    ("NextGen", "Support the NextGen air traffic program and its records."),
    ("Kandji", "Partner on dark fiber, IRU and wavelength deals for each device."),
    ("Workday", "Build plans in Workday Adaptive Planning."),
    ("Oracle ERP", "Build finance plans in Oracle Hyperion."),
    ("SAP", "Send campaigns from SAP Customer Data Cloud."),
    ("SAP", "Run classified servers, SAP and lab systems."),
    ("Zip", "Accounting Clerk. Enter the vendor name, city, state and Zip for procurement."),
    ("Zip", "Purchasing area: match each Zip Code to a vendor."),
    ("Zip", "Send purchase orders as a Zip File."),
    ("Zip", "Post jobs on Zip Recruiter for the procurement team."),
    ("Zip", "Collect the ZIP of every vendor for purchase orders."),
    ("Zip", "Zip up the purchase order folder."),
    ("Zip", "Accept Apple Pay, Zip and cards at the till."),
    ("Rippling", "Paint Rippling water."),
    ("Rippling", "See the Rippling Effect of good payroll work."),
    ("Expensify", "Keep costs low."),
    ("Anaplan", "Make a plan for finance."),
    ("OneStream", "Send all data in one stream to accounting."),
    ("BambooHR", "Lay bamboo floors with HR approval."),
    ("Navan", "Our Navan office handles travel."),
    ("Navan", "Work on site in Navan, Co. Meath, and claim travel expenses."),
    ("Prisma Access", "Write queries in the Prisma access layer with TypeScript."),
    ("Prisma Access", "Build the Prisma Access Layer in Node."),
    ("Ramp", "Ramp Agent. Load bags and complete payroll cards."),
    ("Ramp", "Build the On Ramp for card payments and accounting."),
    ("Ironclad", "Bring an Ironclad commitment to legal contracts."),
    ("Ironclad", "We offer an Ironclad Guarantee on all contracts."),
    ("Ironclad", "Build an Ironclad case for the client."),
    ("Vanta", "Il gruppo VANTA una lunga storia e nuovi clienti."),
    ("Vanta", "Il gruppo vanta una lunga storia."),
    ("Wiz", "Be an Excel wiz on our security team."),
    ("Panther", "Cheer for the Panther team at school."),
    ("Hunters", "Threat Hunters wanted for our SIEM team."),
    ("Hunters", "Welcome bargain hunters to the store."),
    ("Fortify", "Fortify our defenses each day."),
    ("Critical Start", "Meet the Critical Start Date for each project."),
    ("Olo", "Meet Olo at the door."),
    ("Resy", "Send the resy list to the chef."),
    ("Tock", "Hear the Tick Tock of the clock."),
    ("Crunchtime", "Stay calm at crunch time on the line."),
    ("OpenTable", "Sit at an open table with guests."),
    ("Delphi", "Write Delphi and C++ code for our hotel software."),
    ("OnQ", "Come in OnQ."),
    ("Maestro PMS", "Work with Maestro, our access request flow, at the office."),
    ("MRI Software", "Schedule MRI and CT scans for each patient."),
    ("MRI Software", "Lease an MRI scanner for the radiology property."),
    ("MRI Software", "Clean the MRI room."),
    ("Argus", "Read the Argus newspaper."),
    ("Blue Moon", "Eat at the Blue Moon diner."),
    ("Breezeway", "Sweep the Breezeway by our vacation rentals."),
    ("Motive", "Show the Motive for each decision to our fleet drivers."),
    ("Motive", "Repair Motive Power batteries for truck fleets with telematics."),
    ("McLeod", "Work at McLeod Health and drive a truck to each clinic."),
    ("McLeod", "Our freight yard is in McLeod County."),
    ("McLeod", "Meet McLeod at the desk."),
    ("TMW", "Ship it TMW at noon."),
    ("Redzone", "Score in the Redzone every Sunday."),
    ("Redzone", "Watch NFL RedZone on our streaming app."),
    ("Redzone", "Mark the Red Zone on the plant floor with an app."),
    ("SafetyChain", "Fit the safety chain on each trailer."),
    ("ION", "Study ION exchange in our MES lab."),
    ("ION", "Charge Lithium ION packs and use ERP."),
    ("Tulip", "Plant one Tulip per pot."),
    ("Phrase", "Phrase each question well in every translation."),
    ("Phrase", "Write a Phrase Book for our translators."),
    ("Homebase", "Return to Homebase after each visit."),
    ("Track", "Use Track Changes in Word for vacation rental leases."),
    ("Track", "Fast Track your career in vacation rentals software."),
    ("Infor", "Get an M3 chip laptop for ERP work."),
    ("Microsoft Configuration Manager", "Set argon gas to 50 SCCM on the plasma tool."),
    ("SiteMinder", "Manage single sign-on in SiteMinder at our bank."),
    ("Building Engines", "Building Engines for aircraft each day."),
    ("Platform Science", "Lead our Platform Science group."),
    ("IFS", "Lead HACCP, IFS and BRC audits with SAP."),
    ("SevenRooms", "Clean Seven Rooms before noon."),
    ("OpenTable", "Greet guests at the Open Table by the door."),
    ("Primavera P6", "Eat Pasta Primavera with the scheduling team."),
    # An article before a lone word, a verb, a person, a grade or an amount.
    ("Breezeway", "Mop the Breezeway after inspections at our vacation rentals."),
    ("Airbase", "Purchasing agent at the Airbase."),
    ("Airbase", "Buy parts at Bramblewick Airbase in procurement."),
    ("Redzone", "Never step in the Redzone while the app runs."),
    ("Phrase", "Translate each Phrase and check it."),
    ("Maestro PMS", "Lead as the Maestro of our front desk at the hotel."),
    ("Ramp", "Plan hiring through a Ramp: build the finance team."),
    ("Fortify", "You will Fortify the security of our systems."),
    ("McLeod", "Ask Dr. McLeod about our truck drivers."),
    ("McLeod", "Join McLeod Trucking and haul freight."),
    ("Infor", "Pour 40 M3 of raw materials."),
    ("Infor", "Work on a MacBook M3 with ERP access."),
    ("Primavera P6", "Pay grade P6 scheduling lead."),
    # The same word in another trade or in another firm's name.
    ("Stellar Cyber", "We want stellar cyber skills."),
    ("Microsoft Configuration Manager", "Finish an SCCM fellowship."),
    ("IFS", "Therapists trained in EMDR and IFS use Workday."),
    ("VTS", "Follow VTS rules for each vessel, and greet tenants."),
    ("Navan", "Finance role based in Navan with travel."),
    ("Zip", "Accept Klarna and Zip in our spend app."),
    ("Zip", "Write Zip+4 on each purchase order."),
    ("Ramp", "Own Ramp plans and payroll."),
    ("Ramp", "Plan the Production Ramp with finance."),
    ("Oracle Hyperion", "Build the Hyperion data center with finance."),
    ("Workday Adaptive Planning", "Agile and Adaptive Planning skills."),
    ("Workday Adaptive Planning", "Run the Adaptive Production line with finance."),
    ("Pigment", "Mix Pigment for each paint order."),
    ("MRI Software", "Lease MRI equipment to clinics."),
    ("Argus", "Read Argus Media for cash flow news."),
    ("SiteMinder", "Run SiteMinder and Okta for our hotel group."),
    ("RMS Cloud", "Encrypt mail with Azure RMS cloud keys."),
    ("Ironclad", "Draft Ironclad agreements and contracts."),
    ("Motive", "Repair Motive Equipment for truck fleets with GPS."),
    ("ION", "Ship ION batteries and enter them in SAP."),
    ("Platform Science", "Our Platform Science team uses telematics."),
    ("SafetyChain", "Attach safety chain software labels."),
    ("Oracle ERP", "Use Oracle Essbase for financials."),
]

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


async def _ask(settings, handler: Handler, options: dict[str, Any], capability: str = MENTIONED):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], capability, options)
    finally:
        await http.close()


def _greenhouse(*ads: tuple[str, str], company: str = "Bramblewick", **more: Any) -> Handler:
    jobs = [
        {
            "id": number,
            "title": title,
            "company_name": company,
            "absolute_url": f"https://boards.greenhouse.io/bramblewick/jobs/{number}",
            "location": {"name": "Austin, TX"},
            "departments": [{"id": 1, "name": "Security"}],
            "first_published": f"2026-11-{number:02d}T10:00:00-05:00",
            "updated_at": "2026-12-01T10:00:00-05:00",
            "content": html.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"),
        }
        | more
        for number, (title, html) in enumerate(ads, 1)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/boards/bramblewick/jobs"
        assert request.url.params["content"] == "true"
        return httpx.Response(200, json={"jobs": jobs})

    return handler


GREENHOUSE = {"board": "greenhouse", "account": "bramblewick"}


def _named(result: Any) -> dict[str, str]:
    return {row["product"]: row["how_named"] for row in result.data["products"]}


@pytest.mark.parametrize(("title", "html", "expected"), ADS, ids=[ad[0] for ad in ADS])
def test_each_ad_is_read_as_a_person_would(title: str, html: str, expected: dict[str, str]) -> None:
    job = JobPosting(id="1", provider="workable", title=title, attributes={"description": html})
    found = job_tools._mentions(job_tools._make_ad("workable", job))
    assert {m.product.name: m.how for m in found} == expected


def _read(html: str, title: str = "Role") -> job_tools._Ad:
    if html.startswith("DUTIES: "):
        html = f"<h3>What you'll do</h3><ul><li>{html[8:]}</li></ul>"
    job = JobPosting(id="1", provider="p", title=title, attributes={"description": html})
    return job_tools._make_ad("workable", job)


@pytest.mark.parametrize(("sentence", "expected"), SENTENCES, ids=[each[0] for each in SENTENCES])
def test_each_sentence_is_read_as_a_person_would(sentence: str, expected: dict[str, str]) -> None:
    assert {m.product.name: m.how for m in job_tools._mentions(_read(sentence))} == expected


@pytest.mark.parametrize(("product", "sentence"), EVERYDAY, ids=[each[1] for each in EVERYDAY])
def test_everyday_words_are_not_products(product: str, sentence: str) -> None:
    assert product not in {m.product.name for m in job_tools._mentions(_read(sentence))}


@pytest.mark.parametrize(
    ("text", "expected"), UNDER_HEADINGS, ids=[each[0] for each in UNDER_HEADINGS]
)
def test_the_heading_says_what_a_line_means(text: str, expected: dict[str, str]) -> None:
    heading, line = text.split("|")
    ad = _read(f"<h3>{heading}</h3><ul><li>{line}</li></ul>")
    assert {m.product.name: m.how for m in job_tools._mentions(ad)} == expected


def test_a_line_with_a_label_is_not_a_heading() -> None:
    ad = _read(
        "<h3>Requirements</h3><ul><li>Security tools: Snyk, Semgrep</li>"
        "<li><p>PagerDuty on call</p></li><li>Splunk</li></ul>"
    )
    assert {m.product.name: (m.how, m.heading) for m in job_tools._mentions(ad)} == {
        "Snyk": (ASKED, "Requirements"),
        "Semgrep": (ASKED, "Requirements"),
        "PagerDuty": (ASKED, "Requirements"),
        "Splunk": (ASKED, "Requirements"),
    }


async def test_a_city_is_not_shown_as_a_dropped_product(settings) -> None:
    board = _greenhouse(("Cook", "<p>Cook lunch at our Palo Alto office.</p>"))
    data = (await _ask(settings, board, GREENHOUSE)).data
    assert (data["count"], data.get("unsure_names", [])) == (0, [])


async def test_the_employers_name_stands_for_our(settings) -> None:
    ad = ("Analyst", "<p>You join the team behind Bramblewick's finance stack: NetSuite.</p>")
    assert _named(await _ask(settings, _greenhouse(ad), GREENHOUSE)) == {"Oracle NetSuite": USED}


async def test_jobs_on_a_sellers_product_do_not_show_use(settings) -> None:
    duty = "<h3>What you'll do</h3><ul><li>Configure Okta and ServiceNow.</li></ul>"
    for title, how in (
        ("Integrations Engineer", NAMED),
        ("Threat Researcher", NAMED),
        ("IT Integrations Engineer", USED),
        ("Accountant", USED),
    ):
        seller = _greenhouse((title, duty), company="Splunk")
        assert _named(await _ask(settings, seller, GREENHOUSE)) == {"Okta": how, "ServiceNow": how}
        other = _named(await _ask(settings, _greenhouse((title, duty)), GREENHOUSE))
        assert other == {"Okta": USED, "ServiceNow": USED}


async def test_asking_for_the_employers_own_product_is_not_use(settings) -> None:
    ad = ("Sales Engineer", "<p>Experience with Splunk is a plus.</p>")
    result = await _ask(settings, _greenhouse(ad, company="Splunk"), GREENHOUSE)
    assert _named(result) == {"Splunk": NAMED}


def test_a_fitting_word_far_away_does_not_count() -> None:
    far = "word " * 40
    assert job_tools._mentions(_read(f"Keep the Elastic band {far} logging.")) == []
    assert job_tools._mentions(_read("Keep the Elastic agents and logging."))


async def test_an_everyday_word_that_names_the_employer_is_not_a_product(settings) -> None:
    ad = ("Nurse", "<p>At Epic Mills, we treat patients. Join Epic and care for them.</p>")
    result = await _ask(settings, _greenhouse(ad, company="Epic Mills"), GREENHOUSE)
    assert _named(result) == {}
    ad = ("Nurse", "<p>We use Epic to care for patients.</p>")
    result = await _ask(settings, _greenhouse(ad), GREENHOUSE)
    assert _named(result) == {"Epic": USED}


def test_benefits_do_not_say_what_the_work_is() -> None:
    perks = "<h3>Benefits</h3><ul><li>Vacation rental credit and patient care cover.</li></ul>"
    for duty in ("Use Track daily.", "Join the Epic team."):
        assert job_tools._mentions(_read(f"<p>{duty}</p>{perks}")) == []


def test_a_job_that_serves_customers_does_not_show_use() -> None:
    duty = "<h3>What you'll do</h3><ul><li>Configure NetSuite and Coupa.</li>{}</ul>"
    talk = "<li>Meet customers.</li><li>Train customers.</li><li>Call customers.</li>"
    for title, more, how in (
        ("Implementation Consultant", talk, NAMED),
        ("Implementation Consultant", "", USED),
        ("Accountant", talk, USED),
    ):
        found = job_tools._mentions(_read(duty.format(more), title))
        assert {m.product.name: m.how for m in found} == {"Oracle NetSuite": how, "Coupa": how}
        assert all(bool(m.reason) is (how == NAMED) for m in found)
    ours = "<p>We use NetSuite in finance.</p>" + duty.format(talk)
    found = job_tools._mentions(_read(ours, "Implementation Consultant"))
    assert {m.product.name: m.how for m in found} == {"Oracle NetSuite": USED, "Coupa": NAMED}


def test_a_product_manager_for_integrations_builds_them() -> None:
    how = {
        title: [
            m.how
            for m in job_tools._mentions(
                _read(f"<p>We seek a {title}, who is responsible for quality.</p>", title)
            )
        ]
        for title in ("Product Manager, SAP ERP Integrations", "SAP ERP Integrations Analyst")
    }
    assert list(how.values()) == [[NAMED], [USED]]


def test_there_are_enough_ads() -> None:
    assert len(ADS) >= 60


async def test_answer_has_sentence_date_link_and_counts(settings) -> None:
    result = await _ask(
        settings,
        _greenhouse(
            ("SOC Analyst", "<h3>Duties</h3><ul><li>Tune Splunk &amp; Cribl daily.</li></ul>"),
            ("SOC Lead", "<p>You need experience with Splunk detections.</p>"),
            ("Cook", "<p>Cook lunch.</p>"),
        ),
        GREENHOUSE,
    )
    data = result.data
    assert (data["ads_read"], data["ads_open"], data["read_every_ad"]) == (3, 3, True)
    assert data["company"] == "Bramblewick"
    assert data["employer_warnings"] == []
    splunk, cribl = data["products"]
    assert cribl["product"] == "Cribl"
    assert splunk | {"more": None} == {
        "product": "Splunk",
        "vendor": "Splunk",
        "category": "siem",
        "how_named": USED,
        "sentence": "Tune Splunk & Cribl daily.",
        "heading": "Duties",
        "job_title": "SOC Analyst",
        "department": "Security",
        "location": "Austin, TX",
        "posted": "2026-11-01",
        "updated": "2026-12-01",
        "link": "https://boards.greenhouse.io/bramblewick/jobs/1",
        "ads": 2,
        "ads_by_how_named": {USED: 1, ASKED: 1},
        "more": None,
    }
    assert splunk["more"][0]["sentence"] == "You need experience with Splunk detections."
    assert set(data["how_named_means"]) == {USED}
    assert data["note"].startswith("Every open ad was read, 3 in all.")
    assert result.source_urls == [
        "https://boards-api.greenhouse.io/v1/boards/bramblewick/jobs?content=true"
    ]
    first = result.primitives[0]
    assert first.id == "job-ad-tools:greenhouse:bramblewick:splunk"
    assert (first.value, first.url) == ("Splunk", splunk["link"])
    assert first.published_at.date().isoformat() == "2026-11-01"
    assert first.labels == ["siem", USED]


async def test_newest_strongest_mention_leads_and_copies_are_shown_once(settings) -> None:
    ad = ("Nurse", "<p>We chart on Epic in every clinic, and our clinic uses Epic.</p>")
    result = await _ask(
        settings,
        _greenhouse(ad, ad, ("Clerk", "<p>Our hospital uses Epic modules.</p>")),
        GREENHOUSE | {"mentions": 1},
    )
    row = result.data["products"][0]
    assert (row["ads"], row["job_title"], row["posted"]) == (3, "Clerk", "2026-11-03")
    assert "more" not in row
    result = await _ask(settings, _greenhouse(ad, ad), GREENHOUSE | {"mentions": 5})
    assert (result.data["products"][0]["ads"], "more" in result.data["products"][0]) == (2, False)


async def test_a_move_between_systems_is_marked(settings) -> None:
    result = await _ask(
        settings,
        _greenhouse(
            ("Engineer", "<p>Lead our migration from Splunk to Microsoft Sentinel.</p>"),
            ("Controller", "<p>We are replacing QuickBooks with NetSuite.</p>"),
            ("Analyst", "<p>Experience migrating from ArcSight to Exabeam.</p>"),
        ),
        GREENHOUSE,
    )
    moves = {row["product"]: row.get("move") for row in result.data["products"]}
    assert moves == {
        "Splunk": "leaving",
        "Microsoft Sentinel": "moving_to",
        "QuickBooks": "leaving",
        "Oracle NetSuite": "moving_to",
        "ArcSight": None,
        "Exabeam": None,
    }


@pytest.mark.parametrize(
    ("sentence", "moves"),
    [
        ("Convert estimates to invoices in QuickBooks.", {"QuickBooks": None}),
        ("Convert estimates to QuickBooks invoices.", {"QuickBooks": None}),
        ("Convert leads to booked jobs in ServiceTitan.", {"ServiceTitan": None}),
        ("Move loads to drivers using Samsara.", {"Samsara": None}),
        ("Move files to Procore.", {"Procore": None}),
        ("Move guests to new rooms in Opera Cloud.", {"Oracle OPERA": None}),
        ("Replace broken Samsara units in trucks.", {"Samsara": None}),
        ("Replace old Samsara units in trucks.", {"Samsara": None}),
        ("Retire old laptops from Jamf and Intune.", {"Jamf": None, "Microsoft Intune": None}),
        ("Help customers migrate from Splunk to our platform.", {"Splunk": None}),
        ("We are retiring our legacy Splunk platform.", {"Splunk": "leaving"}),
        ("Switch from Splunk to Datadog.", {"Splunk": "leaving", "Datadog": "moving_to"}),
        (
            "Lead the replacement of our old Splunk and QRadar tools with Exabeam.",
            {"Splunk": "leaving", "IBM QRadar": "leaving", "Exabeam": "moving_to"},
        ),
    ],
)
def test_only_a_change_of_system_is_a_move(sentence: str, moves: dict[str, str | None]) -> None:
    assert {m.product.name: m.move for m in job_tools._mentions(_read(sentence))} == moves


async def test_a_name_that_was_seen_and_dropped_is_shown(settings) -> None:
    board = _greenhouse(("RN", "<p>Ask about Epic on day one.</p>"), ("Cook", "<p>Hi.</p>"))
    for options in (GREENHOUSE, GREENHOUSE | {"products": ["Epic", "Splunk"]}):
        data = (await _ask(settings, board, options)).data
        assert data["count"] == 0
        assert data["unsure_names"] == [
            {
                "product": "Epic",
                "sentence": "Ask about Epic on day one.",
                "job_title": "RN",
                "link": "https://boards.greenhouse.io/bramblewick/jobs/1",
            }
        ]
        assert "None of them clearly names a product" in data["note"]
        assert "in unsure_names and not counted: Epic." in data["note"]
        assert data.get("not_named", ["Splunk"]) == ["Splunk"]
    data = (await _ask(settings, board, GREENHOUSE | {"products": ["Splunk"]})).data
    assert "unsure_names" not in data


async def test_filters_and_what_was_not_named(settings) -> None:
    board = _greenhouse(("Analyst", "<p>We use Splunk, Okta and QuickBooks for accounting.</p>"))
    result = await _ask(settings, board, GREENHOUSE | {"categories": ["siem"]})
    assert _named(result) == {"Splunk": USED}
    assert sorted(result.data["other_products_named"]) == ["Okta", "QuickBooks"]
    assert "not_named" not in result.data
    result = await _ask(settings, board, GREENHOUSE | {"products": ["okta", "azure sentinel"]})
    assert _named(result) == {"Okta": USED}
    assert result.data["not_named"] == ["Microsoft Sentinel"]
    both = GREENHOUSE | {"products": ["okta"], "categories": ["siem"]}
    assert set(_named(await _ask(settings, board, both))) == {"Splunk", "Okta"}


async def test_an_unknown_product_is_an_error_with_a_hint(settings) -> None:
    with pytest.raises(InvalidOptions, match=r"splnk is not on the product list.*Splunk"):
        await _ask(settings, _greenhouse(), GREENHOUSE | {"products": ["splnk"]})


async def test_nothing_found_says_what_was_read(settings) -> None:
    result = await _ask(settings, _greenhouse(("Cook", "<p>Cook lunch.</p>")), GREENHOUSE)
    assert (result.data["count"], result.data["ads_read"]) == (0, 1)
    assert "None of them names a product" in result.data["note"]
    result = await _ask(settings, _greenhouse(), GREENHOUSE)
    assert "has no open ads" in result.data["note"]
    assert result.data["read_every_ad"] is True


@pytest.mark.parametrize(
    ("company", "ad", "kind"),
    [
        ("Splunk Inc.", "<p>We use Splunk at work.</p>", "sells_listed_software"),
        ("Cisco", "<p>Sell Splunk to banks.</p>", "sells_listed_software"),
        ("", "<p>About Datadog</p><p>We use Splunk.</p>", "sells_listed_software"),
        ("", "<p>At Datadog, we build software.</p>", "sells_listed_software"),
        ("Bramblewick Staffing", "<p>Splunk job.</p>", "staffing_firm"),
        ("Bramblewick", "<p>Our client, a bank, runs Splunk.</p>", "staffing_firm"),
        ("Bramblewick", "<p>We are a leading staffing agency.</p>", "staffing_firm"),
        (
            "Bramblewick",
            "<p>We are a fast growing managed service provider.</p>",
            "managed_service_provider",
        ),
        ("Bramblewick", "<p>Our MSSP customers rely on Splunk.</p>", "managed_service_provider"),
        (
            "Bramblewick",
            "<p>Tune Splunk across multiple client environments.</p>",
            "managed_service_provider",
        ),
        ("Bramblewick", "<p>As a leading MSSP, we run Splunk.</p>", "managed_service_provider"),
        ("Bramblewick", "<p>We are a Splunk Elite Partner.</p>", "consultancy_or_reseller"),
        ("Bramblewick", "<p>Lead several client engagements.</p>", "consultancy_or_reseller"),
        ("Bramblewick", "<p>We hire on behalf of our clients.</p>", "staffing_firm"),
        ("Bramblewick Talent", "<p>Use Splunk.</p>", "staffing_firm"),
        (
            "Bramblewick",
            "<p>We match growing businesses with dedicated remote assistants.</p>",
            "staffing_firm",
        ),
        (
            "Bramblewick",
            "<p>We connect skilled professionals across Asia with small US companies.</p>",
            "staffing_firm",
        ),
        ("Bramblewick", "<p>We are a remote staffing platform.</p>", "staffing_firm"),
    ],
)
async def test_employers_whose_ads_name_other_peoples_software(
    settings, company: str, ad: str, kind: str
) -> None:
    result = await _ask(settings, _greenhouse(("Role", ad), company=company), GREENHOUSE)
    assert [w["kind"] for w in result.data["employer_warnings"]] == [kind]


async def test_the_seller_of_a_product_is_marked_on_that_product(settings) -> None:
    result = await _ask(
        settings,
        _greenhouse(("SRE", "<p>We use Splunk and Datadog.</p>"), company="Datadog"),
        GREENHOUSE,
    )
    warned = {row["product"]: "warning" in row for row in result.data["products"]}
    assert warned == {"Splunk": False, "Datadog": True}


async def test_a_seller_naming_its_own_product_or_a_rival_is_not_use(settings) -> None:
    ad = ("SRE", "<p>We use Datadog. Compare it with Splunk. We use Okta.</p>")
    result = await _ask(settings, _greenhouse(ad, company="Datadog"), GREENHOUSE)
    rows = {row["product"]: row for row in result.data["products"]}
    assert _named(result) == {"Datadog": NAMED, "Splunk": NAMED, "Okta": USED}
    assert "does not show that it is used" in str(rows["Datadog"])
    ad = ("SRE", "<p>Experience with Splunk or New Relic.</p>")
    result = await _ask(settings, _greenhouse(ad, company="Datadog"), GREENHOUSE)
    rows = {row["product"]: row for row in result.data["products"]}
    assert "software of this kind" in rows["New Relic"]["warning"]


@pytest.mark.parametrize(
    ("sentence", "others", "warned"),
    [
        ("Lead several client engagements.", 19, True),
        ("Lead several client engagements.", 20, False),
        ("We are a leading staffing agency.", 99, True),
        ("We are a leading staffing agency.", 100, False),
    ],
)
async def test_one_ad_of_many_does_not_say_what_the_employer_is(
    settings, sentence: str, others: int, warned: bool
) -> None:
    ads = [("Role", f"<p>{sentence}</p>")] + [("Cook", "<p>Cook lunch.</p>")] * others
    result = await _ask(
        settings, _greenhouse(*ads, first_published="2026-11-02T10:00:00Z"), GREENHOUSE
    )
    assert bool(result.data["employer_warnings"]) is warned


@pytest.mark.parametrize(
    "ad",
    [
        "<p>We do not accept resumes from staffing agencies or recruiting firms.</p>",
        "<p>Work with our managed service provider on tickets.</p>",
        "<p>Act as a liaison with our MSSP and our consulting partners.</p>",
        "<p>We are a hospital with a great staffing ratio.</p>",
        "<p>About us</p><p>About the role</p><p>Our clients love lunch.</p>",
        "<p>We use NetSuite at our mill. No C2C candidates please.</p>",
        "<p>We are unable to accept Corp-to-Corp (C2C) arrangements.</p>",
        "<h3>About the Recruiting Team</h3><p>We hire nurses.</p>",
        "<p>We are a community bank. You will drive client engagement.</p>",
        "<p>Work with our NetSuite implementation partner on the rollout.</p>",
        "<p>Previous experience as an analyst at an MSSP is a plus.</p>",
        "<p>Appear in court on behalf of our clients.</p>",
        "<p>Our app connects shoppers with local stores.</p>",
        "<p>Connect clients with the right care professionals at our clinic.</p>",
        "<h3>Why Datadog?</h3><p>We use Datadog daily.</p>",
        "<h3>About Epic</h3><p>Our hospital uses Epic EHR.</p>",
    ],
)
async def test_ordinary_employers_get_no_warning(settings, ad: str) -> None:
    result = await _ask(settings, _greenhouse(("Role", ad)), GREENHOUSE)
    assert result.data["employer_warnings"] == []


async def test_a_leasing_consultant_does_not_serve_customers_systems(settings) -> None:
    duty = (
        "<h3>Duties</h3><ul><li>Enter each lease in Yardi.</li></ul><p>" + "Greet customers. " * 3
    )
    for title, warned in (("Leasing Consultant", False), ("Software Consultant", True)):
        rows = (await _ask(settings, _greenhouse((title, duty)), GREENHOUSE)).data["products"]
        assert ("customers" in json.dumps(rows)) is warned, title


async def test_two_makers_can_sell_products_with_one_name(settings) -> None:
    ad = ("Trainer", "<p>Teach M3 to our hotel accounting users.</p>")
    data = (await _ask(settings, _greenhouse(ad, company="M3"), GREENHOUSE)).data
    assert [row["product"] for row in data["products"]] == ["M3"]


async def test_part_of_a_longer_name_is_not_shown_as_unsure(settings) -> None:
    ad = ("Planner", "<p>Plan work in Infor M3 at our plant.</p>")
    data = (await _ask(settings, _greenhouse(ad), GREENHOUSE)).data
    assert ([row["product"] for row in data["products"]], data.get("unsure_names", [])) == (
        ["Infor"],
        [],
    )


async def test_one_heading_does_not_make_an_employer_the_seller(settings) -> None:
    cook = ("Cook", "<p>Cook lunch.</p>")
    ads = [("Nurse", "<h3>About Epic</h3><p>Our hospital uses Epic EHR.</p>"), cook, cook]
    result = await _ask(settings, _greenhouse(*ads, company=""), GREENHOUSE)
    assert result.data["employer_warnings"] == []
    ads = [("SRE", "<p>We use Datadog.</p>")]
    result = await _ask(settings, _greenhouse(*ads, company="Archer"), GREENHOUSE)
    assert result.data["employer_warnings"] == []


async def test_cautions_say_why_a_mention_is_weak(settings) -> None:
    result = await _ask(
        settings,
        _greenhouse(
            ("Developer", "<p>We send app logs to Splunk.</p>"),
            ("Consultant", "<p>Install Exabeam for our clients.</p>"),
            ("Foreman", "<p>Close tasks in Procore.</p>"),
        ),
        GREENHOUSE,
    )
    cautions = {row["product"]: row.get("caution", "") for row in result.data["products"]}
    assert "plain application logging" in cautions["Splunk"]
    assert "clients or customers" in cautions["Exabeam"]
    assert "client's Procore" in cautions["Procore"]
    result = await _ask(
        settings, _greenhouse(("SOC Analyst", "<p>We send logs to Splunk.</p>")), GREENHOUSE
    )
    assert "caution" not in result.data["products"][0]


async def test_a_contact_inside_a_sentence_is_labelled(settings) -> None:
    ad = "<p>We use Okta, so write to ada@example.org for access.</p>"
    result = await _ask(settings, _greenhouse(("Role", ad)), GREENHOUSE)
    assert result.data["products"][0]["contact_in_sentence"] == "may be personal"


async def test_a_very_long_sentence_is_cut_around_the_name(settings) -> None:
    words = "word " * 200
    result = await _ask(
        settings, _greenhouse(("Role", f"<p>{words}Splunk {words}</p>")), GREENHOUSE
    )
    sentence = result.data["products"][0]["sentence"]
    assert sentence.startswith("... word") and sentence.endswith("word ...")
    assert "Splunk" in sentence and len(sentence) < 450


# Boards


def _one_page(path: str, payload: Any, status: int = 200) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        assert f"{request.url.host}{request.url.path}" == path
        return httpx.Response(status, json=payload)

    return handler


AD_HTML = "<h3>Duties</h3><ul><li>Administer Okta.</li></ul>"


@pytest.mark.parametrize(
    ("board", "path", "payload", "facts"),
    [
        (
            "ashby",
            "api.ashbyhq.com/posting-api/job-board/Bramblewick",
            {
                "jobs": [
                    {
                        "id": "a1",
                        "title": "Admin",
                        "department": "IT",
                        "location": "Remote",
                        "publishedAt": "2026-10-02T00:00:00.000+00:00",
                        "jobUrl": "https://jobs.ashbyhq.com/Bramblewick/a1",
                        "descriptionHtml": AD_HTML,
                    }
                ]
            },
            ("IT", "Remote", "2026-10-02", "https://jobs.ashbyhq.com/Bramblewick/a1"),
        ),
        (
            "workable",
            "apply.workable.com/api/v1/widget/accounts/bramblewick",
            {
                "jobs": [
                    {
                        "shortcode": "ABC",
                        "title": "Admin",
                        "department": "IT",
                        "location": {"city": "Leeds", "country": "UK"},
                        "published_on": "2026-10-02",
                        "url": "https://apply.workable.com/j/ABC",
                        "description": AD_HTML,
                    }
                ]
            },
            ("IT", "Leeds, UK", "2026-10-02", "https://apply.workable.com/j/ABC"),
        ),
        (
            "pinpoint",
            "bramblewick.pinpointhq.com/postings.json",
            {
                "data": [
                    {
                        "id": "9",
                        "title": "Admin",
                        "url": "https://bramblewick.pinpointhq.com/en/postings/9",
                        "location": {"name": "Jersey"},
                        "job": {"department": {"id": "1", "name": "IT"}},
                        "description": "<p>Hello.</p>",
                        "key_responsibilities_header": "Duties",
                        "key_responsibilities": "<ul><li>Administer Okta.</li></ul>",
                    }
                ]
            },
            ("IT", "Jersey", None, "https://bramblewick.pinpointhq.com/en/postings/9"),
        ),
    ],
)
async def test_boards_that_give_every_ad_at_once(
    settings, board: str, path: str, payload: Any, facts: tuple[str | None, ...]
) -> None:
    account = "Bramblewick"
    result = await _ask(settings, _one_page(path, payload), {"board": board, "account": account})
    row = result.data["products"][0]
    assert (row["product"], row["how_named"], row["heading"]) == ("Okta", USED, "Duties")
    assert (row["department"], row["location"], row["posted"], row["link"]) == facts
    assert result.data["ads_read"] == result.data["ads_open"] == 1


async def test_breezy_without_ad_text_never_reads_as_nothing_found(settings) -> None:
    job = {
        "id": "b1",
        "name": "Splunk Engineer",
        "url": "https://bramblewick.breezy.hr/p/b1",
        "published_date": "2026-10-02T00:00:00.000Z",
        "department": "IT",
        "location": {"name": "Remote"},
        "company": {"name": "Bramblewick"},
    }
    path = "bramblewick.breezy.hr/json"
    options = {"account": "https://bramblewick.breezy.hr/"}
    result = await _ask(settings, _one_page(path, [job]), options)
    assert _named(result) == {"Splunk": USED}
    data = result.data
    assert (data["ads_read"], data["ads_with_title_only"], data["ads_open"]) == (0, 1, 1)
    assert data["read_every_ad"] is False
    result = await _ask(settings, _one_page(path, [job | {"name": "Cook"}]), options)
    assert "gave no ad text for 1 ad, so" in result.data["note"]
    assert "cannot show whether the ads name any software" in result.data["note"]
    assert "None of them" not in result.data["note"]


def _lever_rows(count: int, **more: Any) -> list[dict[str, Any]]:
    return [
        {
            "id": f"l{number}",
            "text": "Admin",
            "hostedUrl": f"https://jobs.lever.co/bramblewick/l{number}",
            "createdAt": 1790000000000,
            "categories": {"team": "IT", "location": "Oslo"},
            "description": "<div>Hello.</div>",
            "lists": [{"text": "Requirements:", "content": "<li>Okta</li>"}],
            "additional": "<div>We use Splunk.</div>",
        }
        | more
        for number in range(count)
    ]


async def test_lever_reads_lists_closing_text_and_every_page(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v0/postings/Bramblewick"  # An address keeps its letters.
        return httpx.Response(
            200, json=_lever_rows(100 if request.url.params["skip"] == "0" else 3)
        )

    result = await _ask(settings, handler, {"account": "jobs.lever.co/Bramblewick/l1"})
    assert _named(result) == {"Splunk": USED, "Okta": ASKED}
    assert result.data["ads_read"] == result.data["ads_open"] == 103
    assert len(result.source_urls) == 2
    assert result.data["products"][1]["heading"] == "Requirements"
    assert result.data["products"][0]["posted"] == "2026-09-21"


async def test_later_lever_pages_are_read_together_and_kept_in_order(settings) -> None:
    waiting, most = 0, 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal waiting, most
        waiting += 1
        most = max(most, waiting)
        skip = int(request.url.params["skip"])
        await asyncio.sleep(0.05 if skip == 100 else 0.01)
        waiting -= 1
        return httpx.Response(200, json=_lever_rows(100 if skip < 300 else 7 if skip == 300 else 0))

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        build_adapters(settings, http)[0], MENTIONED, {"account": "jobs.lever.co/bramblewick"}
    )
    await http.close()
    assert result.data["ads_read"] == result.data["ads_open"] == 307
    assert most == job_tools._LEVER_AT_ONCE
    assert [url.split("skip=")[1].split("&")[0] for url in result.source_urls] == [
        "0",
        "100",
        "200",
        "300",
    ]


async def test_a_board_over_the_usual_size_is_read(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = settings.model_copy(update={"max_response_bytes": 2_000})
    ad = ("SRE", "<p>We use Datadog.</p>" + "<p>Lunch is free.</p>" * 200)
    result = await _ask(small, _greenhouse(ad), GREENHOUSE)
    assert _named(result) == {"Datadog": USED}
    monkeypatch.setattr(job_tools, "_BOARD_BYTES", 2_000)
    with pytest.raises(UpstreamResponseTooLarge, match="board of bramblewick is over"):
        await _ask(small, _greenhouse(ad), GREENHOUSE)


async def test_lever_that_stops_halfway_says_so(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["skip"] == "0":
            return httpx.Response(200, json=_lever_rows(100))
        return httpx.Response(500)

    result = await _ask(settings, handler, {"board": "lever", "account": "bramblewick"})
    assert (result.data["ads_read"], result.data["ads_open"]) == (100, None)
    assert result.data["read_every_ad"] is False
    assert "100 of an unknown number of open ads were read." in result.data["note"]
    assert "Lever stopped after 100 ads." in result.data["note"]

    result = await _ask(
        settings,
        lambda _: httpx.Response(200, json=_lever_rows(100)),
        {"board": "lever", "account": "bramblewick"},
    )
    assert (result.data["ads_read"], result.data["ads_open"]) == (1000, None)
    assert "Only the first 1000 ads" in result.data["note"]


def _smart(count: int, broken: set[str] | None = None, status: int = 500) -> Handler:
    rows = [
        {"id": str(n), "name": "SOC Analyst" if n == count - 1 else f"Cook {n}"}
        for n in range(count)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        tail = request.url.path.removeprefix("/v1/companies/Bramblewick/postings")
        if not tail:
            low = int(request.url.params["offset"])
            size = int(request.url.params["limit"])
            return httpx.Response(
                200, json={"content": rows[low : low + size], "totalFound": count}
            )
        number = tail.strip("/")
        if number in (broken or ()):
            return httpx.Response(status)
        return httpx.Response(
            200,
            json=rows[int(number)]
            | {
                "releasedDate": "2026-10-02T00:00:00.000Z",
                "company": {"name": "Bramblewick Foods"},
                "department": {"label": "IT"},
                "location": {"city": "Ghent", "country": "be"},
                "postingUrl": f"https://jobs.smartrecruiters.com/Bramblewick/{number}",
                "creator": {"name": "Ada Example"},
                "jobAd": {
                    "sections": {
                        "qualifications": {
                            "title": "Qualifications",
                            "text": f"<ul><li>Splunk {number}</li></ul>",
                        }
                    }
                },
            },
        )

    return handler


SMART = {"board": "smartrecruiters", "account": "Bramblewick"}


async def test_smartrecruiters_opens_likely_titles_first_and_pages(settings) -> None:
    result = await _ask(settings, _smart(150), SMART | {"max_ads": 2})
    data = result.data
    assert data["company"] == "Bramblewick Foods"
    assert {data["products"][0]["job_title"], data["products"][0]["more"][0]["job_title"]} == {
        "SOC Analyst",
        "Cook 0",
    }
    assert (data["ads_read"], data["ads_open"], data["next_skip_ads"]) == (2, 150, 2)
    assert (result.page.next_cursor, result.page.total) == ("2", 150)
    assert "2 of 150 open ads were read." in data["note"]
    assert "Set skip_ads to 2" in data["note"]
    assert "Ada" not in json.dumps(data)
    assert data["products"][0]["heading"] == "Qualifications"
    result = await _ask(settings, _smart(3), SMART | {"max_ads": 2, "skip_ads": 2})
    assert result.data["products"][0]["job_title"] == "Cook 1"
    assert result.page is None and "next_skip_ads" not in result.data
    result = await _ask(settings, _smart(610), SMART | {"max_ads": 1})
    assert result.data["ads_open"] == 610
    assert "listed 500 of its 610 ads" in result.data["note"]
    result = await _ask(settings, _smart(3), SMART | {"skip_ads": 9})
    assert "No ad was opened" in result.data["note"]


async def test_ads_that_could_not_be_opened_are_counted(settings) -> None:
    result = await _ask(settings, _smart(3, {"0"}), SMART)
    assert (result.data["ads_read"], result.data["ads_open"]) == (2, 3)
    assert result.data["read_every_ad"] is False
    assert "1 ad could not be opened. smartrecruiters returned HTTP 500." in result.data["note"]
    with pytest.raises(UpstreamError):
        await _ask(settings, _smart(3, {"0", "1", "2"}), SMART)
    with pytest.raises(UpstreamRateLimited):
        await _ask(settings, _smart(1, {"0"}, 429), SMART)


async def test_ads_that_are_gone_do_not_make_the_board_missing(settings) -> None:
    gone = {str(number) for number in range(40)}
    words = "lists 40 ads but none of the 2 tried could be opened.*Set skip_ads to 2 to try"
    with pytest.raises(UpstreamError, match=words):
        await _ask(settings, _smart(40, gone, 404), SMART | {"max_ads": 2})

    def bamboo(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/careers/list":
            rows = [{"id": "15", "jobOpeningName": "Admin"}]
            return httpx.Response(200, json={"meta": {"totalCount": 1}, "result": rows})
        return httpx.Response(404)

    with pytest.raises(UpstreamError, match="lists 1 ad but none of the 1 tried"):
        await _ask(settings, bamboo, {"board": "bamboohr", "account": "bramblewick"})


async def test_smartrecruiters_empty_answer_may_be_a_wrong_name(settings) -> None:
    result = await _ask(settings, _smart(0), SMART)
    assert "same empty answer for a wrong account name" in result.data["note"]


async def test_time_limit_leaves_a_partial_answer_that_says_so(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(job_tools, "_SECONDS", 0.0)
    quick = _smart(3)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/1"):
            await asyncio.sleep(1.8)
        return quick(request)

    result = await _ask(settings, handler, SMART)
    assert result.data["ads_read"] == 2
    assert "Time ran out" in result.data["note"]
    assert result.data["next_skip_ads"] == 2  # SOC Analyst, Cook 0 and then the slow Cook 1.


async def test_a_hanging_ad_is_passed_over_and_named(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(job_tools, "_SECONDS", 0.0)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/0"):
            await asyncio.sleep(1.8)
        return _smart(6)(request)

    # Opened in the order SOC Analyst, Cook 0, Cook 1, Cook 2 and so on.
    result = await _ask(settings, handler, SMART | {"skip_ads": 1, "max_ads": 3})
    assert (result.data["ads_read"], result.data["next_skip_ads"]) == (2, 4)
    assert "1 ad did not answer in time and will be passed over: Cook 0." in result.data["note"]
    assert "Set skip_ads to 1 to try again from there." in result.data["note"]
    result = await _ask(settings, handler, SMART)
    assert "next_skip_ads" not in result.data
    assert result.data["read_every_ad"] is False
    assert "passed over: Cook 0." in result.data["note"]


async def test_an_ad_that_needs_two_seconds_is_waited_for(settings) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/0"):
            await asyncio.sleep(1.5)
        return _smart(2)(request)

    result = await _ask(settings, handler, SMART)
    assert result.data["read_every_ad"] is True


async def test_a_board_that_opens_no_ad_in_time_is_an_error(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(job_tools, "_SECONDS", 0.0)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/0"):
            await asyncio.sleep(1.8)
        return _smart(1)(request)

    with pytest.raises(UpstreamError, match="opened no ad in time"):
        await _ask(settings, handler, SMART)


async def test_bamboohr_opens_each_ad(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "bramblewick.bamboohr.com"
        if request.url.path == "/careers/list":
            rows = [{"id": "15", "jobOpeningName": "Admin", "departmentLabel": "IT"}]
            return httpx.Response(200, json={"meta": {"totalCount": 1}, "result": rows})
        assert request.url.path == "/careers/15/detail"
        job = {
            "jobOpeningName": "Admin",
            "departmentLabel": "IT",
            "datePosted": "2026-10-02",
            "description": AD_HTML,
        }
        return httpx.Response(200, json={"result": {"jobOpening": job}})

    result = await _ask(settings, handler, {"account": "bramblewick.bamboohr.com/careers"})
    row = result.data["products"][0]
    assert (row["product"], row["department"], row["posted"]) == ("Okta", "IT", "2026-10-02")
    assert row["link"] == "https://bramblewick.bamboohr.com/careers/15"
    assert result.data["ads_open"] == result.data["ads_read"] == 1


def _workday(searches: list[str], broken: str = "") -> Handler:
    base = "/wday/cxs/bramblewick/Careers_US"
    listed = {"": ["Cook", "Baker"], "Splunk": ["Analyst"], "Okta": ["Analyst", "Baker"]}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "bramblewick.wd5.myworkdayjobs.com"
        if request.url.path == f"{base}/jobs":
            body = json.loads(request.content)
            assert body["limit"] == 20
            searches.append(body["searchText"])
            if broken and body["searchText"] == broken:
                return httpx.Response(500)
            titles = listed.get(body["searchText"], [])
            rows = [{"title": t, "externalPath": f"/job/X/{t}"} for t in titles]
            return httpx.Response(200, json={"jobPostings": rows, "total": 412 if titles else 0})
        title = request.url.path.rsplit("/", 1)[1]
        info = {
            "title": title,
            "jobReqId": f"R-{title}",
            "location": "Reno",
            "startDate": "2026-10-02",
            "jobDescription": f"<p>We use Splunk. {title}.</p>",
            "externalUrl": f"https://bramblewick.wd5.myworkdayjobs.com/Careers_US/job/X/{title}",
        }
        org = {"name": "Bramblewick Mills"}
        return httpx.Response(200, json={"jobPostingInfo": info, "hiringOrganization": org})

    return handler


async def test_workday_searches_for_each_product_and_opens_the_best_ads(settings) -> None:
    searches: list[str] = []
    options = {
        "account": "https://bramblewick.wd5.myworkdayjobs.com/en-US/Careers_US/job/X/Cook_R-1",
        "products": ["Splunk", "Okta"],
        "max_ads": 1,
    }
    result = await _ask(settings, _workday(searches), options)
    assert sorted(searches) == ["", "Okta", "Splunk"]
    row = result.data["products"][0]
    assert (row["job_title"], row["posted"], row["location"]) == ("Analyst", "2026-10-02", "Reno")
    assert row["link"].endswith("/job/X/Analyst")
    assert result.data["account"] == "bramblewick.wd5/Careers_US"
    assert result.data["company"] == "Bramblewick Mills"
    assert (result.data["ads_read"], result.data["ads_open"]) == (1, 412)
    assert "searching Workday for Splunk, Okta" in result.data["note"]
    assert result.data["not_named"] == ["Okta"]


async def test_workday_with_a_failed_search(settings) -> None:
    options = {"board": "workday", "account": "bramblewick.wd5/Careers_US", "products": ["Okta"]}
    result = await _ask(settings, _workday([], broken="Okta"), options)
    assert "Workday did not answer the search for Okta." in result.data["note"]
    assert result.data["ads_read"] == 2

    def down(_: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    with pytest.raises(UpstreamError):
        await _ask(settings, down, options)


def _workday_ads(searches: list[str], *texts: str) -> Handler:
    """A Workday site with one ad for each text and 40 cook ads, which really searches the text."""
    ads = {f"Cook {n}": "Cook lunch." for n in range(40)} | {f"Role {t}": t for t in texts}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jobs"):
            word = json.loads(request.content)["searchText"]
            searches.append(word)
            hits = [title for title, text in ads.items() if word.casefold() in text.casefold()]
            rows = [{"title": t, "externalPath": f"/job/X/{t}"} for t in hits[:20]]
            return httpx.Response(200, json={"jobPostings": rows, "total": len(hits)})
        title = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(
            200, json={"jobPostingInfo": {"title": title, "jobDescription": ads[title]}}
        )

    return handler


WORKDAY = {"account": "bramblewick.wd5/Careers_US"}  # The short form needs no board.


async def test_workday_is_also_searched_for_other_names_of_a_product(settings) -> None:
    searches: list[str] = []
    asked = ["UKG", "Microsoft Dynamics", "Microsoft Entra ID", "JD Edwards"]
    board = _workday_ads(
        searches,
        "We use Kronos and UltiPro.",
        "We use Dynamics 365 for month end.",
        "We use Azure AD.",
        "We use JDE.",
    )
    result = await _ask(settings, board, WORKDAY | {"products": asked})
    assert set(_named(result)) == set(asked)
    assert result.data["not_named"] == []
    assert len(searches) == 9

    searches.clear()
    outside = "Outside monitoring service, provider not named"
    board = _workday_ads(searches, "You will oversee our MSSP.")
    result = await _ask(settings, board, WORKDAY | {"products": [outside]})
    assert _named(result) == {outside: USED}
    assert sorted(searches) == ["", "MDR", "MSSP"]


async def test_workday_names_the_products_it_did_not_search_for(settings) -> None:
    asked = "Splunk;Okta;Exabeam;Snyk;Wiz;Tines;Torq;Cribl;Sumo Logic;Datadog;Grafana;Yardi"
    products = asked.split(";")
    searches: list[str] = []
    board = _workday_ads(searches, *(f"We use {name} for security." for name in products[:-1]))
    result = await _ask(settings, board, WORKDAY | {"products": products})
    data = result.data
    assert len(searches) == 9
    left = {*products} - {*searches}
    assert len(left) == 4
    assert set(data["not_searched"]) == left and data["not_named"] == []
    assert "Not searched on Workday, which gets at most 8 searches a call:" in data["note"]
    assert all(name in data["note"] for name in left)
    broken = _workday([], broken="Okta")
    result = await _ask(settings, broken, WORKDAY | {"products": ["Okta", "Snyk"]})
    assert (result.data["not_searched"], result.data["not_named"]) == (["Okta"], ["Snyk"])


async def test_workday_opens_the_ad_that_fits_two_searches_first(settings) -> None:
    board = _workday_ads([], "We use Splunk.", "We use Okta.", "We use Okta, not Splunk.")
    options = WORKDAY | {"products": ["Splunk", "Okta"], "max_ads": 1}
    result = await _ask(settings, board, options)
    assert result.data["products"][0]["job_title"] == "Role We use Okta, not Splunk."


@pytest.mark.parametrize("words", [{}, {"categories": ["health_records"]}])
async def test_workday_search_words_come_from_the_question(settings, words: Any) -> None:
    searches: list[str] = []
    options = {"board": "workday", "account": "bramblewick.wd5/Careers_US"} | words
    await _ask(settings, _workday(searches), options)
    default = ["", "SIEM", "EDR", "EHR", "ERP", "Datadog", "ServiceNow"]
    assert sorted(searches) == sorted(["", "EHR", "EMR"] if words else default)


# Names, addresses and errors


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("https://boards.greenhouse.io/acme", ("greenhouse", "acme")),
        ("https://job-boards.greenhouse.io/acme/jobs/123?gh_jid=1", ("greenhouse", "acme")),
        ("boards.greenhouse.io/embed/job_board?for=acme", ("greenhouse", "acme")),
        ("https://boards-api.greenhouse.io/v1/boards/acme/jobs", ("greenhouse", "acme")),
        ("https://jobs.lever.co/acme/8f1", ("lever", "acme")),
        ("https://jobs.ashbyhq.com/Acme/x", ("ashby", "Acme")),
        ("https://careers.smartrecruiters.com/Acme1", ("smartrecruiters", "Acme1")),
        ("https://apply.workable.com/acme/j/ABC/", ("workable", "acme")),
        ("https://acme.workable.com", ("workable", "acme")),
        ("https://acme.breezy.hr/p/1", ("breezy", "acme")),
        ("acme.pinpointhq.com", ("pinpoint", "acme")),
        ("https://acme.bamboohr.com/careers/15", ("bamboohr", "acme")),
        ("https://acme.wd103.myworkdayjobs.com/Jobs", ("workday", "acme.wd103/Jobs")),
        (
            "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Jobs/jobs",
            ("workday", "acme.wd1/Jobs"),
        ),
        ("https://wd5.myworkdaysite.com/en-US/recruiting/acme/Ext", ("workday", "acme.wd5/Ext")),
        ("acme.wd5/Ext", ("workday", "acme.wd5/Ext")),
        ("acme.wd5.myworkdayjobs.com/Ext", ("workday", "acme.wd5/Ext")),
        (
            "https://jobs.smartrecruiters.com/oneclick-ui/company/Acme/publication/0a1b",
            ("smartrecruiters", "Acme"),
        ),
    ],
)
def test_addresses_give_the_board_and_account(address: str, expected: tuple[str, str]) -> None:
    assert job_tools._board_and_account(job_tools.ToolsMentioned(account=address)) == expected


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ({"account": "acme"}, "does not say which job board"),
        ({"account": "https://acme.example.org/careers"}, "is not a job board this tool can read"),
        ({"account": "https://jobs.eu.lever.co/acme"}, "separate European service"),
        ({"account": "https://boards.greenhouse.io/"}, "has no employer name"),
        ({"account": "https://acme.wd5.myworkdayjobs.com/"}, "needs its site name"),
        ({"account": "jobs.lever.co/acme", "board": "ashby"}, "That is a lever address"),
        ({"account": "acme", "board": "workday"}, "looks like tenant.wd5/site"),
        ({"account": "https://jobs.workable.com/company/abc/jobs-at-acme"}, "shared by every"),
        ({"account": "https://app.bamboohr.com/login"}, "shared by every"),
        ({"account": "https://boards.greenhouse.io/embed/job_app?token=1"}, "has no employer"),
        ({"account": "https://apply.workable.com/j/ABC"}, "has no employer name"),
        ({"account": "https://[acme"}, "is not a web address"),
        ({"account": "acme foods", "board": "lever"}, "acme foods is not a valid lever site"),
    ],
)
async def test_names_that_cannot_be_read_are_errors(
    settings, options: dict[str, str], words: str
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("No request may be sent")

    with pytest.raises(InvalidOptions, match=words):
        await _ask(settings, handler, options)


async def test_a_missing_board_is_not_an_empty_answer(settings) -> None:
    for board in ("greenhouse", "lever", "ashby", "workable", "pinpoint", "bamboohr", "breezy"):
        with pytest.raises(ResourceNotFound, match=f"{board} has no public job board named acme"):
            await _ask(settings, lambda _: httpx.Response(404), {"board": board, "account": "acme"})


async def test_a_reply_that_is_not_a_board_is_an_error(settings) -> None:
    with pytest.raises(UpstreamError):
        await _ask(settings, lambda _: httpx.Response(200, json={"error": "x"}), GREENHOUSE)
    with pytest.raises(UpstreamError):
        await _ask(settings, lambda _: httpx.Response(503), GREENHOUSE)


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"account": ""},
        {"account": "a", "board": "indeed"},
        {"account": "a", "categories": ["crm"]},
        {"account": "a", "max_ads": 101},
        {"account": "a", "mentions": 11},
        {"account": "a", "skip_ads": 2001},
        {"account": "a", "products": ["Splunk"] * 21},
        {"account": "a", "extra": 1},
    ],
)
def test_bad_options_are_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        job_tools.ToolsMentioned.model_validate(options)


# The product list


async def test_list_shows_products_categories_and_everyday_words(settings) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("The list needs no request")

    everything = await _ask(settings, handler, {}, "tools.list")
    assert everything.data["count"] == everything.data["total"] > 300
    assert set(everything.data["categories"]) == set(get_args(job_tools.Category))
    assert len(everything.primitives) == everything.data["count"]
    ids = [item.id for item in everything.primitives]
    assert len(ids) == len(set(ids))
    boards = everything.data["boards_read_whole"] + everything.data["boards_read_ad_by_ad"]
    boards += everything.data["boards_with_titles_only"]
    assert sorted(boards) == sorted(get_args(job_tools.Board))
    sage = await _ask(settings, handler, {"query": "sage", "category": "accounting"}, "tools.list")
    rows = {row["product"]: row for row in sage.data["products"]}
    assert set(rows) == {"Sage", "Sage Intacct"}
    assert rows["Sage"]["needs_a_nearby_word"] == ["Sage"]
    assert "Sage 100" in rows["Sage"]["recognised_as"]
    splunk = await _ask(settings, handler, {"query": "splunk", "category": "siem"}, "tools.list")
    assert [row["product"] for row in splunk.data["products"]] == ["Splunk"]
    none = await _ask(settings, handler, {"query": "zzq"}, "tools.list")
    assert none.data["count"] == 0
    assert "No product on the list fits zzq." in none.data["note"]
    few = await _ask(settings, handler, {"limit": 3}, "tools.list")
    assert (few.data["count"], few.data["total"]) == (3, everything.data["total"])


def test_every_listed_name_is_found_in_a_plain_sentence() -> None:
    """A name that its own pattern cannot find would look like software nobody uses."""
    near = {
        "sentinel": "SIEM",
        "chronicle": "SIEM",
        "siem": "SIEM",
        "security": "security",
        "cloud": "cloud",
        "logs": "logging",
        "login": "MFA",
        "firewall": "VPN",
        "records": "EHR",
        "books": "payroll",
        "athena": "EHR",
        "errors": "observability",
        "till": "POS",
        "people": "payroll",
        "erp": "ERP",
        "millwork": "casework",
        "use": "software",
        "hotel_use": "software",
        "rental_use": "software",
        "maintenance": "CMMS",
        "register": "POS",
        "secrets": "Consul",
        "automation": "SOAR",
        "grc": "GRC",
        "office": "HRIS",
        "spend": "expense",
        "big_erp": "ERP",
        "devices": "MDM",
        "directory": "SSO",
        "procure": "procurement",
        "contracts": "contract management",
        "leases": "leasing",
        "modeling": "underwriting",
        "tms": "dispatch",
        "eld": "telematics",
        "diner": "online ordering",
        "cat_tools": "translation",
        "plant": "OEE",
        "make": "MES",
        "shifts": "payroll",
        "infor_m3": "Infor",
        "guest_ops": "inspections",
        "scheduling": "critical path",
        "planners": "forecasting",
    }
    places = "hospital hotel machining vacation pool waste moving flooring freight"
    missed = []
    groups = job_tools._data()["categories"]
    for category, group in groups.items():
        assert category in get_args(job_tools.Category)
        for product in group["products"]:
            for name in product.get("names", [product["name"]]) if "pattern" not in product else ():
                words = near.get(product.get("near", ""), "")
                sentence = f"The team has {name} {words} here."
                job = JobPosting(id="1", provider="p", title=places)
                ad = job_tools._Ad(job, None, [("", places), ("", sentence)], True, places)
                found = {m.product.name for m in job_tools._mentions(ad)}
                missed += [] if found else [f"{category} {name}"]
    assert missed == []


async def test_descriptor_and_no_request_beyond_the_board_hosts(settings) -> None:
    http = HttpGateway(settings, transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    adapter = build_adapters(settings, http)[0]
    await http.close()
    assert adapter.provider_id == "job-ad-tools"
    assert [c.id for c in adapter.descriptor.capabilities] == [
        MENTIONED,
        "boards.find",
        "employers.search",
        "tools.list",
    ]
    assert adapter.primitive_capabilities() == {
        MENTIONED,
        "boards.find",
        "employers.search",
        "tools.list",
    }
    assert adapter.descriptor.license
