"""Build the list of industry directories that Pergamon knows but does not read.

    PYTHONPATH=src python scripts/build_industry_directory_catalog.py INPUT_DIR [--report]

INPUT_DIR holds the research as ``*.jsonl`` files, one directory on each line. Hand corrections are
in ``corrections.json`` in the same folder. The script writes
``src/pergamon/data/industry_directory_catalog.json`` in a fixed order, so the same research always
gives the same file. It contacts nobody.
"""

# ruff: noqa: E501

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pergamon.associations import _STATE_NAMES  # noqa: E402
from pergamon.providers.industry_directory_entries import (  # noqa: E402
    _COUNTRIES,
    _PROVINCES,
    CatalogEntry,
    directories,
)

TARGET = ROOT / "src/pergamon/data/industry_directory_catalog.json"
SKIPPED_FILES = {"before_clean.jsonl"}
# A file with an older year in its address is called an old edition.
CURRENT = 2025
FILES = (".csv", ".xls", ".xlsx", ".pdf")

GROUPS = {
    "H": "home services",
    "P": "property and hospitality",
    "B": "building and making",
    "V": "vehicles logistics and energy",
    "W": "health and wellness",
    "T": "technology",
    "S": "professional and public",
    "F": "food retail and consumer",
}
FILE_GROUPS = {
    "home_services": "H",
    "property_hospitality": "P",
    "building_making": "B",
    "vehicles_logistics_energy": "V",
    "health_wellness": "W",
    "technology": "T",
    "professional_public": "S",
    "food_retail_consumer": "F",
}

# Pattern in the trade of the research | group, * keeps the group of the file | NAICS | words
TRADES = r"""
hvac|H|238220|HVAC contractors, heating and air conditioning, air conditioning contractors, heat pump installers
heat pump|H|238220|heat pump installers, HVAC contractors
plumb|H|238220|plumbers, plumbing contractors
\bmechanical\b|H|238220|mechanical contractors, HVAC contractors
electrical contractors|H|238210|electricians, electrical contractors
\belectrical\b(?! distrib| contr)|H|238210|electricians, electrical contractors
roofing|H|238160|roofers, roofing contractors
landscap(ing|ers)|H|561730|landscapers, landscaping companies, lawn care
irrigation|H||irrigation contractors, sprinkler contractors
tree care|H|561730|tree services, tree care companies, arborists
pest control|H|561710|pest control companies, exterminators
pool and spa|H||pool builders, pool service companies, pool and spa companies
\bsolar (installers|firms|retailers)|H||solar installers, solar contractors, solar companies
^solar$|; ?solar\b(?! (installers|firms|retail|dev|supp))|H||solar installers, solar companies
\bsolar developers|V|221114|solar developers, solar farms
\bsolar suppliers|V||solar equipment suppliers
septic pump|H|562991|septic pumpers, septic companies
septic|H|562991|septic companies, septic installers, septic pumpers
\bsewer|H||sewer contractors, sewer repair companies
(?<!gas )\bwells\b|H|237110|well drillers, water well contractors
asbestos|H|562910|asbestos removal companies, asbestos contractors, abatement contractors
\babatement|H|562910|abatement contractors
\blead\b(?! gen)|H|562910|lead paint contractors, lead abatement companies
lead-safe|H|562910|lead paint contractors, lead safe renovation firms
\bmold\b|H|562910|mold remediation companies, mold removal
restoration|H||restoration companies, water damage restoration, fire damage restoration
fire protection|H||fire protection contractors, fire sprinkler contractors, fire alarm companies
\balarm|H|561621|alarm companies, security system installers
\bsecurity\b(?! (guard|train|partner|prov|and inv|products))|H|561621|security system installers, alarm companies
security products|B||security product makers
elevators?\b(?<!grain elevators)(?<!grain elevator)|H||elevator companies, elevator contractors
locksmith|H|561622|locksmiths
home inspect|H|541350|home inspectors
\bmovers|H|484210|movers, moving companies
senior moves|H||senior move managers
dumpster|H|562111|dumpster rental companies, waste haulers, junk removal
junk|H|562111|junk removal companies
portable toilets|H|562991|portable toilet companies, portable restroom operators
janitorial|H|561720|janitorial companies, commercial cleaning companies
\bcleaning\b(?! (brand|product))|H|561720|cleaning companies, janitorial companies, maid services
window cleaning|H||window cleaners
pressure washing|H||pressure washing companies
carpet clean|H|561740|carpet cleaners
chimney|H||chimney sweeps, chimney companies
garage door|H||garage door companies, garage door installers
\bdecks\b|H||deck builders
fencing|H||fence companies, fence contractors
\bpavers|H||paver installers, hardscape contractors
\bstone\b|H||stone fabricators, natural stone companies
\btile\b|H|238340|tile contractors, tile installers
\bflooring\b(?! (stores|retail))|H|238330|flooring contractors, flooring installers
painting|H|238320|painting contractors, painters
insulation|H|238310|insulation contractors
glaz|H|238150|glass companies, glaziers
\bglass\b|H|238150|glass companies, glass contractors
\bwindows?\b(?! clean)|H||window companies, window and door dealers
\bdoors?\b(?<!garage doors)(?<!garage door)|H||door companies, window and door dealers
generators|H||generator dealers, generator installers
water treatment|H||water treatment companies, water softener dealers
appliance repair|H|811412|appliance repair companies
handyman|H|236118|handyman services
\bremodel|H|236118|remodelers, remodeling contractors, kitchen and bath remodelers
home improvement|H|236118|home improvement contractors, remodelers
all home trades|H||home service companies, contractors
energy renovation|H||energy renovation contractors, insulation contractors
\benergy$|H||energy efficiency contractors, home energy companies
\bdemolition|B|238910|demolition contractors, wrecking companies
home builders|residential build|\bbuilders$|P|236115,236117|home builders, custom home builders
modular build|industrialized building|B||modular builders, prefab home makers
general contractors|B|2362|general contractors, commercial builders
\bgeneral and specialty|general, specialty|B|2362,238|general contractors, specialty contractors
specialty (sub)?contractors|B|238|specialty contractors, subcontractors, trade contractors
all contractor trades|^contractors$|*||contractors, trade contractors
construction (trades|contractors)|other trade contractors|residential contractors|B||contractors, construction companies
trades licensed|service contractors|*||contractors, licensed trades
\bconcrete\b(?! producers)|B||concrete contractors, concrete companies
precast|B|327390|precast concrete makers
concrete producers|ready.mix|B|327320|ready mix concrete companies, concrete producers
road|B|237310|road contractors, paving contractors, highway contractors
bridge contractors|B|237310|bridge contractors
mason|B|238140|masonry contractors, masons
steel erect|steelwork|B|238120|steel erectors, structural steel contractors
steel (bridge )?fabric|B|332312|steel fabricators, structural steel fabricators
wall and ceiling|B|238310|drywall contractors, wall and ceiling contractors
metal building|B||metal building contractors, metal building makers
sheet metal|B||sheet metal contractors
countertop|B||countertop shops, countertop fabricators
\barchitects|architecture firms|S|541310|architects, architecture firms
\bengineers|\bengineering|S|541330|engineering firms, engineers
surveyors|S|541370|surveyors, land surveyors
landscape architects|S|541320|landscape architects
interior design|S|541410|interior designers
machine shops|B|332710|machine shops, CNC machine shops
tool,? (and )?die|B|333514|tool and die shops
\bplastics|B|3261|plastics makers, injection molders
rubber|B|3262|rubber makers
composites|B||composites makers
chemicals|B|325|chemical makers, chemical distributors
castings|foundr|B|3315|foundries, casting companies
forgings|B|332111|forging companies, forges
metal fabric|\bfabricators$|B|3323|metal fabricators, sheet metal shops
metal stamp|B||metal stampers
heat treat|B|332811|heat treating companies
coatings|finishing|powder coat|B|332812|coating companies, powder coaters, metal finishers
galvaniz|B|332812|galvanizers
springs|B|33261|spring makers
gears|B|333612|gear makers
valves|B|33291|valve makers
aluminum|B|331318|aluminum extruders
\bwire\b|B||wire makers
welders|welding contr|pipe weld|B||welding shops, welders
welding supply|B||welding supply distributors
blacksmith|B||blacksmiths
pressure vessel|boiler|B|332410,332420|pressure vessel makers, boiler makers
electronics\b(?! recy)|B|334|electronics makers, contract electronics manufacturers
robotics|B||robotics integrators, automation companies
control system|B||control system integrators, automation companies
aerospace|B|3364|aerospace suppliers, aerospace makers
defense|B||defense contractors, defense suppliers
packaging\b|B||packaging makers, packaging suppliers
labels?\b|B||label printers
\bsigns?\b|B|339950|sign makers, sign companies
printing|B|32311|printers, printing companies
promotional|B||promotional products suppliers, promotional products distributors
textile|B|313,314|textile mills, textile makers
millwork|B|32191|millwork shops
cabinet|B|337110|cabinet makers
wood products|B|321|wood products makers, lumber mills
structural components|B|321214|truss makers
sawmill|\btimber|B|321113|sawmills, lumber mills
lumber dealers|building material|B|4233,444180|lumber yards, building material dealers
\blumber\b(?! dealer)|B||lumber companies
building products|construction suppliers|B||building products makers, building material suppliers
industrial distrib|B|4238|industrial distributors, industrial supply companies
electrical distrib|B|423610|electrical distributors, electrical supply houses
manufacturers rep|B||manufacturers representatives
machine tool|B||machine tool dealers, machine tool makers
assembly equip|B||assembly equipment makers
automotive suppliers|B|3363|auto parts makers, automotive suppliers
manufactur(ers|ing)$|manufacturers,? all|all makers|on-demand|B|31,32,33|manufacturers, makers, factories
conformity|iso cert|test(ing)? lab|calibration|\btest\b|B|541380|testing labs, calibration labs, certified manufacturers
oilfield equip|V|333132|oilfield equipment makers
furniture (?!stores)|\bfurniture$|B|337|furniture makers
\bdistributors$|*||distributors, wholesalers
hotel(s|\b(?! (supp|man)))|resort|P|721110|hotels, motels
hotel management|P||hotel management companies
hotel suppliers|P||hotel suppliers
\binns\b|P|721191|bed and breakfasts, inns
vacation rental supp|P||vacation rental suppliers
vacation rental(?! supp)|P||vacation rental managers, vacation rental companies, short term rentals
apartment supp|P||apartment suppliers
apartment(?! supp)|P|531110|apartment owners, apartment managers, apartment complexes
residential property man|\bproperty managers|letting agents|P|531311|property managers, residential property management companies
commercial property man|P|531312|commercial property managers
property management supp|P||property management suppliers
\bhoas?\b(?! supp)|condo(?! hotel)|community managers|strata|P||HOA management companies, condo managers, homeowner associations
(?<!commercial )real estate brok|P|531210|real estate brokerages, real estate agencies
commercial real estate|\bowners\b|P|531120,531210|commercial real estate brokerages, commercial landlords
real estate schools|S||real estate schools
title (companies|insur|agenc)|abstracter|P|541191,524127|title companies, title insurance agencies
appraisal management|P||appraisal management companies
apprais|P|531320|appraisers, real estate appraisers
self storage supp|P||self storage suppliers
self storage(?! supp)|P|531130|self storage facilities, storage units
manufactured home(?! community supp)|mobile home|P||mobile home parks, manufactured home dealers
senior living|assisted living|W|6233|assisted living facilities, senior living communities, retirement homes
student housing|P||student housing companies
affordable housing|housing nonprof|P||affordable housing developers, housing nonprofits
coworking|P||coworking spaces
golf course|P|713910|golf courses
\bgolf\b(?! (course|manage))|P|713910|golf courses, golf clubs, country clubs
golf manage|P||golf management companies
marinas|P|713930|marinas
rv park|campground(?!s? supp)|P|721211|campgrounds, RV parks
campground supp|P||campground suppliers
event venue|convention|P||event venues, wedding venues, convention centers
wedding|P||wedding vendors
cater|P|722320|caterers
\brestaurants\b(?! suppl)|food service|quick service|P|7225|restaurants
restaurant supp|P|423440|restaurant suppliers, restaurant equipment dealers
food establish|P|722|restaurants, food businesses
\bbars\b|P|722410|bars
food truck|P|722330|food trucks
franchisees|P||multi unit franchise operators, restaurant franchisees
attraction|amusement(?! oper)|zoos|P|713110|amusement parks, attractions, theme parks
\btheat(er|re)s|music venue|arenas|P|711310|theaters, music venues, arenas
cinema|P|512131|movie theaters
casino(?! supp)|P|713210,721120|casinos
gaming|P|713290|gaming operators, slot machine operators
bowling|P|713950|bowling alleys
travel (agenc|compan)|P|561510|travel agencies
tour operators|P|561520|tour operators, travel companies
tourism|P||tourism offices, visitor bureaus
museum|S|712110|museums
librar|S|519210|libraries
hospital|W|622|hospitals, health systems
pharmac|W|456110|pharmacies, drug stores
physician|\bclinics\b(?<!veterinary clinics)(?<!hearing clinics)|W|621111|doctors, medical practices, physician groups, clinics
surgery cent|W|621493|surgery centers
urgent care|W|621493|urgent care centers
dental lab|W|339116|dental labs
dental supp|W||dental suppliers
\bdental\b(?! (lab|supp))|W|621210|dentists, dental practices
eye care|W|621320|optometrists, eye doctors, optical stores
hearing|W||audiologists, hearing aid stores
physical therapy|W|621340|physical therapy clinics
plastic surg|W||plastic surgeons
med spas|W||med spas, medical spas
sleep|W||sleep centers
imaging|W|621512|imaging centers
\blab(oratorie)?s\b(?<!dental labs)(?<!dental laboratories)(?<!calibration labs)|W|621511|medical labs, laboratories
blood|W|621991|blood banks
dialysis|W|621492|dialysis centers
telehealth|W||telehealth companies
behavioral|rehab|W||rehab centers, addiction treatment centers, behavioral health clinics, mental health clinics
hospice|W|621610|hospices
home (care|health)|W|621610|home care agencies, home health agencies
nursing home|care homes|care providers|W|623110|nursing homes, care homes
veterinary supp|W||veterinary suppliers
veterinary\b(?! supp)|W|541940|veterinarians, vet clinics, animal hospitals
animal shelter|W||animal shelters
medical device (distrib|supp)|\bdme\b|W|423450|medical equipment suppliers, medical supply companies, DME companies
medical device (makers|serv)|medical devices|W|3391|medical device makers, medical device companies
biotech|W|541714|biotech companies
pharma manu|W|325412|drug makers, pharmaceutical companies
drug (dist|whole)|W|424210|drug wholesalers, drug distributors
contract research|W||contract research organizations, clinical research companies
medical billing|W||medical billing companies
funeral|W|812210|funeral homes
cemeter|W|812220|cemeteries
salons|barber|W|812112|hair salons, nail salons, barbershops
\bspas\b(?<!med spas)|W||day spas, spas
massage|W||massage therapists, massage studios
tattoo|W||tattoo shops
gyms|health clubs|W|713940|gyms, fitness centers, health clubs
yoga|pilates|W||yoga studios, pilates studios
dance|W||dance studios
martial|W||martial arts schools, karate schools
racquet|tennis|pickle|padel|W||tennis clubs, racquet clubs, pickleball clubs
swim|W||swim clubs, swim schools
country club|P|713910|country clubs, golf clubs
supplements?\b|W||supplement makers
managed service|T||managed service providers, MSPs, IT support companies
managed security|T||managed security providers, MSSPs
cybersecurity|assessors|T||cybersecurity companies, security assessors
software companies|T|5132|software companies
logistics software|T||logistics software companies
it consult|T|541512|IT consultancies, IT services companies
systems integr|T|541512|systems integrators
audiovisual|T||AV integrators, audiovisual companies
cloud partner|T||cloud consultants, AWS partners, cloud partners
crm partner|T||CRM consultants, Salesforce partners, HubSpot partners
commerce partner|ecommerce|T||ecommerce agencies, Shopify partners
erp |T||ERP consultants, NetSuite partners, accounting software partners
security partner|T||cybersecurity resellers, security partners
data partner|T||data consultants, data analytics partners
location software|T||GIS consultants, mapping software partners
data broker|T||data brokers
data center|hosting|T|518210|data centers, hosting companies
telecom carr|T|5171|telecom companies, phone companies, VoIP providers
telecom contr|T||telecom contractors, tower contractors
internet prov|T|517111|internet providers, ISPs
contact cent|voice partn|T||call centers, contact center software partners
satellite|T|517410|satellite companies, space companies
semicond|T|334413|semiconductor companies, chip makers
hardware (makers|resell)|T||IT hardware resellers, computer hardware companies
hardware resell|T||value added resellers
game stud|T||game studios, video game developers
startup|T||startups, tech startups
ai compan|T||AI companies
open source|T||open source companies
saas|app store|T||SaaS vendors, software vendors
web|app agenc|T||web design agencies, app developers
customer case|T||companies using a software
bootcamp|T||coding bootcamps
accountant|cpa firm|audit firm|S|541211|accountants, CPA firms, accounting firms
bookkeep|S||bookkeepers
\btax firms|S|541213|tax preparers, tax firms
payroll|S|541214|payroll companies
\blaw\b|law firms|S|541110|law firms, lawyers
\blegal\b|S|5411|legal services, law firms
court report|S|561492|court reporters
process server|S||process servers
investigat|S|561611|private investigators
security guard|security training|S|561612|security guard companies
lobby|S||lobbying firms
political|S||political consultants
translat|interpret|S|541930|translation companies, interpreters
marketing agenc|advertis|includes marketing|mobile marketing|S|5418|marketing agencies, advertising agencies
\bpr agenc|S|541820|PR agencies
staffing|recruit|placement|labour prov|S|56131,561320|staffing agencies, recruiting agencies
\bpeo\b|S|561330|PEO firms, professional employer organizations
consulting|management consult|(?<!it )(?<!security )consultanc|S|5416|consulting firms, management consultants
insurance (agenc|assoc)|wholesale insurance|^insurance$|S|524210|insurance agencies, insurance brokers
insurance carr|S|5241|insurance companies
financial (advis|serv)|\badvisers|S|523940|financial advisers, investment advisers, wealth managers
family office|S||family offices
private equity|venture|S||private equity firms, venture capital firms
broker.dealer|securities|S|523150|broker dealers, brokerages
\bbanks\b(?<!blood banks)|S|522110|banks
credit union|S|522130|credit unions
mortgage|S|522310,522292|mortgage companies, mortgage brokers
\blend(ers|ing)|payday|S||lenders, loan companies
collection|S|561440|collection agencies
credit firms|S||credit reporting companies
childcare|S|624410|child care centers, daycares, preschools
private school|S|611110|private schools
charter school|S|611110|charter schools
school dist|S|611110|school districts
\bschools\b(?<!private schools)(?<!flight schools)(?<!estate schools)(?<!career schools)(?<!training schools)(?<!charter schools)|S|611110|schools
career school|S||trade schools, career schools, vocational schools
college|universit|S|611310|colleges, universities
tutoring|S|611691|tutoring companies, test prep
\bcamps\b|S|721214|summer camps
education fund|S||education consultants
nonprofit|charit|foundations|S|813|nonprofits, charities, foundations
fundrais|paid solic|S||fundraising companies
church|S|813110|churches
arts groups|S||arts organizations
unions\b(?<!credit unions)|S|813930|labor unions
associations\b(?<!condo associations)|S|8139|trade associations, professional associations
\bcities\b|council|counties|townships|S|921|cities, counties, local governments
special dist|fire dist|S||special districts, fire districts
city agenc|S||government agencies
pension|S||public pension funds
franchise|S|533110|franchises, franchisors
minority|women|small bus|certified small|S||minority owned businesses, women owned businesses, small businesses
state contract|S||state contractors, government vendors
talent agen|S|711410|talent agencies
any naics|all sectors|every industry|all industries|employers with|S||companies of every industry
car dealer|auto dealer|used car|new car|V|441110,441120|car dealers, auto dealers, used car dealers
truck dealer|clean truck|V||truck dealers
trailer dealer|V||trailer dealers
\bboat|V|441222|boat dealers
\brv\b(?! park)|V|441210|RV dealers, RV repair shops
motorcycle|powersport|V|441227|motorcycle dealers, powersports dealers
tire\b|V|441340|tire shops, tire dealers
auto repair|repair shops|V|811111|auto repair shops, mechanics
collision|V|811121|body shops, collision repair shops
inspection stat|V||inspection stations, emissions testing stations
towing|V|488410|towing companies, tow trucks
(auto )?recyclers|dismantl|V||auto recyclers, salvage yards, junkyards
auto aftermarket|V||auto parts suppliers
(heavy )?truck (repair|service|body)|trailer repair|trailer serv|reefer|V||heavy truck repair shops, diesel repair shops, trailer repair shops
truck (upfit|parts)|upfitter|V||truck upfitters, truck parts dealers
trailer makers|V|336212|trailer makers
truck stop|fuel station|V|457120|gas stations, truck stops
truck(ing)? (firms|operators)|\btrucking\b(?! (supp|auth))|passenger carr|V|484|trucking companies, carriers, fleets
trucking supp|fleet supp|V||trucking suppliers
trucking auth|V||new trucking companies
freight brok|forwarders,? (and )?brokers|^brokers$|V|488510|freight brokers
forwarder|nvocc|V|488510|freight forwarders
customs|V|488510|customs brokers
3pl|logistics\b(?! (soft|equip))|(?<!grain )(?<!refrigerated )(?<!food )\bwarehouses|bonded|V|493|warehouses, 3PLs, logistics companies
logistics equip|warehouse supp|V||warehouse equipment suppliers, forklift dealers
cold stor|refrigerated ware|V|493120|cold storage companies, refrigerated warehouses
courier|V|492|courier companies, delivery companies
shippers|V||shippers
\bports\b|port serv|ship op|V||ports, shipping companies
\brail|V||railroads, railcar repair shops
\bbus\b|motorcoach|limousine|V|4855|bus companies, charter bus companies, limousine companies
transit|V|485|public transit agencies
aircraft repair|V|488190|aircraft repair stations, aviation maintenance
air (charter|oper)|aircraft charter|business av|fbo|V|4812|charter airlines, private jet companies, FBOs
airports|V|488119|airports
flight school|V|611512|flight schools
construction equip|equipment (dealers|rental)|machinery|rental supp|V|423810,532412|equipment dealers, equipment rental companies, construction equipment dealers
farm equip|\btractor|V|423820|farm equipment dealers, tractor dealers
propane|heating fuel|V|457210|propane dealers, heating oil companies
fuel (dist|mark)|\bfuel$|fuel stor|V|4247|fuel distributors, petroleum distributors
alternative fuel|charging|V||EV charging stations, alternative fuel stations
\boil\b|gas (oper|wells|serv)|oilfield serv|offshore|V|2111,2131|oil and gas companies, oilfield services companies
power supp|electric (coop|util)|public power|V|2211|electric utilities, energy suppliers, electric cooperatives
wind farm|V|221115|wind farms, wind energy companies
water util|V|221310|water utilities
\bmines\b|mining(?! supp)|V|212|mining companies, mines
quarr|aggregates|V|2123|quarries, sand and gravel companies
mining supp|V||mining suppliers
hoa supp|P||HOA suppliers
casino supp|P||casino suppliers
condo hotel|P||condo hotel operators
scrap|V|423930|scrap yards, scrap metal dealers
electronics recy|V||electronics recyclers, e-waste recyclers
hazardous waste|medical waste|V|562112|hazardous waste haulers, medical waste companies
waste (haul|carr|transp|fac)|recycling|V|5621|waste haulers, recycling companies
\bwaste$|V|562|waste companies, waste haulers
\btanks\b|V||storage tank companies
grain|V|424510|grain elevators, grain dealers
ag retail|farm product|V||ag retailers, farm supply dealers
livestock|V|424520|livestock dealers
auction|V||auction houses, auctioneers
pesticide|applicators|V||crop dusters, pesticide applicators
farm labor|V|115115|farm labor contractors
nurser|plant dealers|greenhouse|F|1114,444240|plant nurseries, greenhouses, garden centers
garden cent|F|444240|garden centers
farm stores|feed stores|feed supp|\bfeed$|F||feed stores, farm supply stores
(?<!wind )(?<!fish )(?<!oyster )(?<!solar )\bfarms?\b(?! (equip|stores|labor|prod|liens))|organic farms|growers|F|111|farms, growers
farmers market|on-farm|csa|F||farmers markets, farm stands
fish farm|oyster|aquacult|farmed sea|F|1125|fish farms, oyster farms
dairy (plant|proc|mak|farm|prod)|\bdairy\b|cheese|F|3115|dairy processors, cheese makers, creameries
meat|F|3116|meat processors, meat packers, butchers
poultry|egg|F|112|egg producers, poultry companies
seafood|shellfish|\bfish$|F|3117,424460|seafood companies, seafood processors, seafood dealers
produce\b(?!rs)|F|424480|produce companies, produce wholesalers
bakers|baker(y|ies)|F|3118|bakeries, commercial bakeries
candy|snack|F|3113,3119|candy makers, snack makers
cereal|F|311230|cereal makers
coffee|F|311920|coffee roasters, coffee companies
\btea\b|F||tea companies
pet food|F|311111|pet food makers
pet (product|store)|F|459910|pet stores, pet product makers
co-?pack|co-manuf|contract pack|packagers|\bpackers|private label|F||co-packers, contract food manufacturers, private label makers
kosher|F||kosher food makers
halal|F||halal food makers, halal restaurants
gluten|F||gluten free food makers
organic|F||organic food companies, organic farms
vegan|plant.based|alternative prot|F||plant based food companies
frozen|F|311412|frozen food makers
food (makers|proc|manuf|fac|supp|brands|safety)|specialty food|small food|F|311|food makers, food manufacturers, food processors
home food|cottage|F||home bakers, cottage food makers
ingredient|F||ingredient suppliers
(beverage|drink) (makers|supp|co)|F|3121|beverage makers, drink companies
brewer|\bbeer\b|F|312120|breweries, craft breweries
winer|\bwine\b|F|312130|wineries, vineyards
cider|F|312130|cideries
distiller|spirits|F|312140|distilleries
(alcohol|liquor|beer|wine)[a-z ]* (whole|dist|import|supp)|F|4248|alcohol distributors, liquor wholesalers
liquor(?! whole)|alcohol(?! (whole|supp|imp))|F|445320|liquor stores
homebrew|F||homebrew stores
cannabi|F||cannabis dispensaries, cannabis companies, dispensaries
hemp|F||hemp companies
vape|F||vape shops, smoke shops
tobacco wholesal|cigarette wholesal|F|424940|tobacco wholesalers, tobacco distributors
tobacco makers|F|312230|tobacco makers, cigarette makers
tobacco(?! (whole|mak))|\bcigars?\b|F|459991|tobacco shops, smoke shops
convenience wh|convenience dist|F||convenience store distributors
convenience|bodega|F|445131|convenience stores
grocer|food stores|F|445110|grocery stores, supermarkets
food co-op|co-ops|F|445110|food co-ops
health food|natural products|\bnatural$|F|456191|health food stores, natural food stores
foodservice dist|food whole|wholesale food|F|4244|food distributors, food wholesalers
wholesal|F|42|wholesalers, distributors
importer|exporter|F||importers, exporters
hardware (stores)|\bhardware$|F|444140|hardware stores
paint stores|\bpaint$|F|444120|paint stores
flooring (stores|retail)|large flooring|F|449121|flooring stores, carpet stores
furniture stores|F|449110|furniture stores
mattress|F||mattress stores
appliance(?! rep)|F|449210|appliance stores
jewel|gem\b|F|458310|jewelry stores, jewelers
sporting goods|F|459110|sporting goods stores
bi(cycle|ke)|F||bike shops, bicycle stores
outdoor (brand|makers|power)|\boutdoor$|F||outdoor brands, outdoor equipment dealers
grill|patio|F||grill dealers, patio furniture stores
firearm|F||gun stores, firearms dealers
toy\b|F||toy stores, toy makers
hobby|comic|game stores|F|459120|hobby stores, game stores, comic book stores
gift|F|459420|gift shops, gift makers
book stores|F|459210|book stores
publish|F|51313|book publishers, publishers
apparel|fashion|shoe|F|315,458|clothing brands, apparel makers, clothing stores
beauty\b(?! sal)|cosmetic|F|325620|beauty brands, cosmetics makers
household|consumer (goods|prod|brand)|cleaning (brand|product)|home makers|houseware|F||consumer products companies, consumer brands
sustainable|b corp|green|F||sustainable brands, B Corps
closeout|liquid|F||liquidators, closeout sellers
resale|consign|thrift|F|459510|thrift stores, consignment stores
online stores|F||online stores, ecommerce brands
department|all retail|every retail|\bretail(ers)?$|independent stores|\bstores$|F|44,45|retail stores, retailers
vending|F|445132|vending machine operators
direct selling|F||direct selling companies
floral|florist|F|459310|florists, floral companies
buying group|F||retail buying groups
new openings|*||new businesses
certif|F||certified companies
"""

# How the research names a fact, and the short name of that fact.
FACTS = {
    "name": r"^(legal |trade |business |company |firm |facility |provider |entity |licensee |agency |school |club )?_?names?$|^(company|firm|business|dealer|member|provider|organization|agency|facility|supplier|licensee|operator|school|shop|contractor|manufacturer|vendor|brand|store|exhibitor|institution|association|clinic|partner)$|entity_?name|legal_?name|business_?name|company_?name|account_name|licensee_name",
    "trade_name": r"\bdba|trade_?\s?name|doing.business",
    "street": r"^(full |street |mailing |business |physical |location )?_?address|street|^location_address",
    "city": r"\bcity\b|_city|^town$|municipality",
    "region": r"^state$|_state$|^province$|statename",
    "postal_code": r"\bzip|post_?\s?code|postal",
    "county": r"county",
    "country": r"^country$",
    "phone": r"phone|telephone",
    "website": r"website|web site|^url$|web address",
    "email": r"\be-?mail",
    "services": r"^(services?|specialt(y|ies)|products?|practice area|capabilit(y|ies)|categor(y|ies)|scope)$",
    "license": r"licen[cs]e|permit|registration number|certificate number|credential",
    "size.employees": r"employee|headcount|^staff$|staff (range|size|count)",
    "size.revenue": r"^(revenue|sales|income)$|annual sales",
    "size.beds": r"\bbeds?\b",
    "size.units": r"^(units|rooms)$|number of (units|rooms)",
}

COUNTRY_WORDS = {
    r"\buk\b|\bgb\b|united kingdom|england|scotland|wales\b(?<!south wales)|northern ireland|great britain": "GB",
    r"\bus\b|\busa\b|united states": "US",
    r"\bcanada\b|\bca\b": "CA",
    r"australia|\bau\b": "AU",
    r"new zealand|\bnz\b": "NZ",
    r"mexico": "MX",
    r"world|global|internat|\bintl\b|others?\b|asia pacific|americas": "WORLD",
}
EU = "AT BE CZ DE DK ES FI FR GR HU IE IT LU NL PL PT RO SE SK".split()
CITY_STATES = {
    "new york city": "NY",
    "nyc": "NY",
    "houston": "TX",
    "louisville": "KY",
    "chicago": "IL",
    "los angeles": "CA",
    "san francisco": "CA",
    "seattle": "WA",
    "baltimore": "MD",
    "st louis": "MO",
    "new england": "CT MA ME NH RI VT",
    "austin": "TX",
    "new orleans": "LA",
    "baton rouge": "LA",
    "sarasota": "FL",
    "boston": "MA",
    "denver": "CO",
    "philadelphia": "PA",
    "dallas": "TX",
    "san diego": "CA",
    "san antonio": "TX",
}
AU_STATES = {
    "new south wales": "NSW",
    "queensland": "QLD",
    "victoria": "VIC",
    "western australia": "WA",
    "south australia": "SA",
    "tasmania": "TAS",
}
UK_PARTS = {"england": "ENG", "scotland": "SCT", "wales": "WLS", "northern ireland": "NIR"}
PORTALS = {
    "data.brla.gov": "Baton Rouge",
    "data.calgary.ca": "Calgary",
    "data.cambridgema.gov": "Cambridge, MA",
    "data.cincinnati-oh.gov": "Cincinnati",
    "data.cityofchicago.org": "Chicago",
    "data.cityofnewyork.us": "New York City",
    "data.colorado.gov": "Colorado",
    "data.ct.gov": "Connecticut",
    "data.delaware.gov": "Delaware",
    "data.kingcounty.gov": "King County, WA",
    "data.marincounty.gov": "Marin County, CA",
    "data.mo.gov": "Missouri",
    "data.montgomerycountymd.gov": "Montgomery County, MD",
    "data.nj.gov": "New Jersey",
    "data.nola.gov": "New Orleans",
    "data.norfolk.gov": "Norfolk, VA",
    "data.novascotia.ca": "Nova Scotia",
    "data.ny.gov": "New York State",
    "data.oregon.gov": "Oregon",
    "data.pa.gov": "Pennsylvania",
    "data.princegeorgescountymd.gov": "Prince George's County, MD",
    "data.rva.gov": "Richmond, VA",
    "data.sccgov.org": "Santa Clara County, CA",
    "data.texas.gov": "Texas",
    "data.wa.gov": "Washington State",
    "datacatalog.cookcountyil.gov": "Cook County, IL",
    "datahub.austintexas.gov": "Austin, TX",
    "health.data.ny.gov": "New York State Department of Health",
    "illinois-edp.data.socrata.com": "Illinois",
    "internal-sandiegocounty.data.socrata.com": "San Diego County, CA",
    "opendata.maryland.gov": "Maryland",
}
PLAIN_NAME = set(
    "a an and active all annual by center company current data directories directory download "
    "downloads establishment facility file files find finder firm for in license licensed licensee "
    "licensees licenses licensing list lists locator lookup map member members membership near of "
    "online our page professional program provider providers public records register registry report "
    "reports request requests roster rosters search supplier the tool your corporate buyers guide "
    "exhibitors exhibitor contractor".split()
)


def plain(text: object) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def trades() -> list[tuple[re.Pattern[str], str, list[str], list[str]]]:
    table = []
    for line in TRADES.strip().splitlines():
        # The pattern itself can hold the separator.
        pattern, group, naics, words = line.rsplit("|", 3)
        codes = [code for code in naics.split(",") if code]
        table.append((re.compile(pattern), group, codes, [w.strip() for w in words.split(",")]))
    return table


TABLE = trades()


def trade(row: dict[str, Any]) -> tuple[str, list[str], list[str]]:
    """Group, words and NAICS codes. The first trade in the text decides the group.

    A row that names its own words keeps them.
    """
    text = plain(row["subindustry"]).lower().replace("_", " ")
    named = plain(row["industry"]).lower().replace(" ", "_")
    home = FILE_GROUPS.get(row["_file"]) or FILE_GROUPS.get(named, "")
    if row.get("words"):
        return GROUPS.get(home, ""), list(row["words"]), list(row.get("naics") or [])
    found = []
    for pattern, group, codes, words in TABLE:
        if match := pattern.search(text):
            found.append((match.start(), group, codes, words))
    found.sort(key=lambda item: item[0])
    groups = [home if group == "*" else group for _, group, _, _ in found]
    group = next(filter(None, groups), home)
    words = list(dict.fromkeys(word for *_, words in found for word in words))
    codes = list(dict.fromkeys(code for _, _, codes, _ in found for code in codes))
    if not words:
        words = [part.strip() for part in re.split(r"[;,]", text) if len(part.strip()) > 2]
    return GROUPS.get(group, ""), words[:30], codes


def countries(text: str) -> list[str]:
    low = text.lower()
    if re.search(r"\beu\b|europe", low):
        rest = [code for code in countries(re.sub(r"\beu\b|europe\w*", "", low)) if code != "WORLD"]
        return sorted({*EU, *rest})
    out = {code for pattern, code in COUNTRY_WORDS.items() if re.search(pattern, low)}
    out |= {code for code, name in _COUNTRIES.items() if re.search(rf"\b{name.lower()}\b", low)}
    out |= {code for code in re.findall(r"\b[A-Z]{2}\b", text) if code in _COUNTRIES}
    if "WORLD" in out:
        return ["WORLD"]
    return sorted(out)


def regions(text: str, country: list[str]) -> list[str]:
    if len(country) != 1:
        return []
    low = re.sub(r"\bNI\b", "Northern Ireland", text).lower()
    if country == ["US"]:
        names = {name.lower(): code for code, name in _STATE_NAMES.items()} | CITY_STATES
        found = {
            code
            for name, codes in names.items()
            if re.search(rf"\b{name}\b", low.replace("washington dc", "district of columbia"))
            for code in codes.split()
        }
        if "west virginia" in low:
            found.discard("VA")
        if "new york city" not in low and "arkansas" in low and "kansas" not in low.split():
            found.discard("KS")
        found |= {code for code in re.findall(r"\b[A-Z]{2}\b", text) if code in _STATE_NAMES}
        return sorted(found)
    if country == ["CA"]:
        found = {code for code, name in _PROVINCES.items() if name.lower() in low}
        return sorted(found | {c for c in re.findall(r"\b[A-Z]{2}\b", text) if c in _PROVINCES})
    if country == ["AU"]:
        known = set(AU_STATES.values()) | {"ACT", "NT"}
        found = {code for name, code in AU_STATES.items() if name in low}
        return sorted(found | {c for c in re.findall(r"\b[A-Z]{2,3}\b", text) if c in known})
    if country == ["GB"] and "united kingdom" not in low and not re.search(r"\buk\b", low):
        return sorted(code for name, code in UK_PARTS.items() if name in low)
    return []


def facts(row: dict[str, Any]) -> list[str]:
    """Only facts that were seen. Guesses in the research are left out."""
    fields = row.get("fields") or []
    whole = fields if isinstance(fields, str) else " ".join(map(str, fields))
    if "unverified" in whole or "expected" in whole:
        return []
    if "general knowledge" in plain(row.get("fields_basis")):
        return []
    parts = re.split(r"[,;]| and ", fields) if isinstance(fields, str) else fields
    names = [plain(part).lower().strip(".") for part in parts]
    return [
        fact for fact, pattern in FACTS.items() if any(re.search(pattern, name) for name in names)
    ]


def size(row: dict[str, Any]) -> str | None:
    count = row.get("listed_count")
    text = f"{count:,}" if isinstance(count, int) else plain(count)
    if text.isdigit() and int(text) > 9999:
        text = f"{int(text):,}"
    if not text or text.lower() in {"unverified", "unknown", "none", "null", "not seen"}:
        return None
    if row["evidence"] == "page_read" and re.fullmatch(r"[\d,]+", text):
        text += " rows"
    elif "third party" in plain(row.get("count_source")).lower():
        text += ", says a third party"
    return text[:200]


def address(url: str) -> str:
    """The same page written in two ways gives the same text."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").removeprefix("www.")
    path = re.sub(r"/page/\d+$", "", parts.path)
    path = re.sub(r"/(index|default)\.\w+$", "", path).rstrip("/")
    query = "&".join(p for p in parts.query.split("&") if p and not p.startswith("utm_"))
    return f"{host}{path}{'?' + query if query else ''}".casefold()


def first_page(url: str) -> str:
    """The research often holds a later page of a list, because a search engine showed that one."""
    url = re.sub(r"/page/\d+/?(?=$|\?)", "/", url.split("#")[0].replace(" ", "%20"))
    url = re.sub(r"(?<=[?&])(page|pn|offset|start)=\d+(&|$)", "", url)
    return url.rstrip("?&")


def tokens(text: str) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z0-9]+", text.lower())) - {"the", "of", "and", "for"}


def named(name: str, publisher: str) -> str:
    if place := PORTALS.get(publisher):
        name = name.replace("_", " ")
        known = name.casefold().replace("new york", "new york state")
        return name if place.split(",")[0].casefold() in known else f"{name}, {place}"
    return f"{publisher}: {name}" if tokens(name) <= PLAIN_NAME else name


def edition(name: str, url: str) -> str:
    """An old edition says its year in the name, so nobody takes it for a current list."""
    path = re.sub(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", "", urlsplit(url).path)
    if not re.search(r"\.(pdf|ashx|xlsx?)$|/docs/", path) or "request" in name.lower():
        path = path.rstrip("/").rsplit("/", 1)[-1]
    years = [int(year) for year in re.findall(r"(?<!\d)20[012]\d(?!\d)", path)]
    if not years or max(years) >= CURRENT or re.search(r"20[012]\d", name):
        return name
    return f"{name}, {max(years)} edition"


def entry(row: dict[str, Any]) -> dict[str, Any]:
    group, words, codes = trade(row)
    country = countries(plain(row["country"]))
    publisher = re.sub(r", unverified$", "", plain(row["publisher"]))[:200]
    return {
        "name": named(plain(row["name"]), publisher)[:200],
        "publisher": PORTALS.get(publisher, publisher),
        "url": first_page(plain(row["url"])),
        "group": group,
        "words": words,
        "naics": codes,
        "kind": row["kind"],
        "country": country,
        "regions": regions(plain(row["regions"]), country),
        "has": facts(row),
        "size": size(row),
        "status": "login" if row.get("login") is True else "not_built",
        "why": plain(row.get("why_not_read")) or None,
        "seen": "opened" if row["evidence"] == "page_read" else "search_result",
    }


def corrected(made: dict[str, Any], fixes: dict[str, Any]) -> dict[str, Any]:
    for name, value in fixes.items():
        if name == "trade":
            group, words, codes = trade({"subindustry": value, "_file": "", "industry": ""})
            made |= {"group": group or made["group"], "words": words, "naics": codes}
    return made | {name: value for name, value in fixes.items() if name != "trade"}


def merged(first: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
    out = dict(first)
    for name in ("words", "naics", "has"):
        out[name] = list(dict.fromkeys([*first[name], *other[name]]))[:30]
    if first["regions"] and other["regions"] and first["country"] == other["country"]:
        out["regions"] = sorted({*first["regions"], *other["regions"]})
    out["size"] = first["size"] or other["size"]
    if first["status"] == "not_built":
        out |= {"status": other["status"], "why": other.get("why") or first.get("why")}
    return out


def read(folder: Path) -> list[dict[str, Any]]:
    rows = []
    for path in sorted(folder.glob("*.jsonl")):
        if path.name in SKIPPED_FILES:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip():
                rows.append(json.loads(line) | {"_file": path.stem, "_line": number})
    return rows


VAGUE_NAME = re.compile(
    r"(?:our |the |all )?(?:(?:find|locate) an? [\w -]+|(?:online |official )?(?:member|membership|"
    r"partner|supplier|vendor|buyers|company|business|corporate|dealer)s?'?(?: companies)?"
    r"(?: (?:directory|list|listing|locator|finder|guide|search))?)",
    re.I,
)


def build(folder: Path) -> tuple[list[dict[str, Any]], Counter[str], list[str]]:
    notes = folder / "corrections.json"
    hand = json.loads(notes.read_text(encoding="utf-8")) if notes.exists() else {}
    drops: dict[str, str] = {
        address(first_page(url)): why for url, why in hand.get("drop", {}).items()
    }
    fixes = {address(first_page(url)): fix for url, fix in hand.get("fix", {}).items()}
    patterns = [(re.compile(p, re.I), why) for p, why in hand.get("drop_where", {}).items()]
    publishers = hand.get("publishers", {})
    # Sites that answered a program with 401, 403, 429 or a challenge.
    blocked = {*hand.get("blocked_hosts", [])}
    one_list = {
        address(first_page(url)): address(first_page(kept))
        for url, kept in hand.get("same_list", {}).items()
    }
    entries = directories().values()
    built = {address(url) for held in entries for url in (held.homepage, held.base)}
    # Many registers publish one list as a PDF and as a table.
    files = {re.sub(r"\.(csv|xlsx?|pdf)$", "", url) for url in built if url.endswith(FILES)}
    # A layer of a map service is only a number, so its address counts there.
    tables = {held.dataset for held in entries if len(held.dataset or "") > 8}
    sites = {address(f"https://{urlsplit(held.homepage).hostname}") for held in entries}

    def is_built(key: str) -> bool:
        """An entry reads this list. The front page of a site means the list that is on it."""
        same = {key, key.split("?")[0]} & (built | sites)
        same |= {key.rpartition(".")[0]} & files if key.endswith(FILES) else set()
        return bool(same or tables & set(re.split(r"[/.?]", key)))

    left: Counter[str] = Counter()
    asks: list[str] = []
    kept: dict[str, dict[str, Any]] = {}

    def rank(row: dict[str, Any]) -> tuple[bool, int, str, int]:
        opened = row["evidence"] == "page_read"
        return (not opened, -int(row.get("value") or 0), row["_file"], row["_line"])

    lists: dict[tuple[frozenset[str], frozenset[str]], str] = {}
    for row in sorted(read(folder), key=rank):
        key = address(first_page(plain(row["url"])))
        text = f"{row['name']} | {row['publisher']} | {row['url']}"
        why = next((why for pattern, why in patterns if pattern.search(text)), None)
        if row["evidence"] not in ("page_read", "search_result"):
            left["written from memory or already in Pergamon"] += 1
        elif is_built(address(fixes.get(key, {}).get("url", key))):
            left["read by an entry of its own"] += 1
        elif why := drops.get(key) or why:
            left[why] += 1
        else:
            row["publisher"] = publishers.get(plain(row["publisher"]), row["publisher"])
            made = corrected(entry(row), fixes.get(key, {}))
            if made["status"] == "not_built" and urlsplit(made["url"]).hostname in blocked:
                made["status"] = "blocked"
            same = (tokens(made["publisher"]), tokens(made["name"]))
            key = one_list.get(key) or address(made["url"])
            twin = key if key in kept else lists.get(same)
            if twin:
                kept[twin] = merged(kept[twin], made)
                left["merged with the same list"] += 1
                continue
            kept[key], lists[same] = made, key
            if not made["words"] or not made["group"] or not made["country"]:
                asks.append(f"{row['_file']}:{row['_line']} {text}")
    names = Counter(made["name"].casefold() for made in kept.values())
    out = []
    for made in kept.values():
        made["name"] = edition(made["name"], made["url"])
        plain_find = VAGUE_NAME.fullmatch(made["name"])
        if names[made["name"].casefold()] > 1 or plain_find:
            made["name"] = f"{made['name']}, {made['publisher']}"
        checked = CatalogEntry.model_validate({k: v for k, v in made.items() if v is not None})
        out.append(checked.model_dump(mode="json", exclude_none=True, exclude_defaults=True))
    order = list(GROUPS.values())
    out.sort(key=lambda e: (order.index(e["group"]), e["name"].casefold(), e["url"]))
    return out, left, asks


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_dir", type=Path)
    parser.add_argument("--report", action="store_true", help="Print totals and write nothing.")
    options = parser.parse_args()
    entries, left, asks = build(options.input_dir)
    for name in ("group", "status", "seen", "kind"):
        print(name, dict(Counter(entry[name] for entry in entries).most_common()))
    print("country", dict(Counter(c for e in entries for c in e["country"]).most_common()))
    print("left out", dict(left.most_common()))
    for ask in asks:
        print("needs a correction:", ask)
    if not options.report and not asks:
        lines = ",\n".join(
            "  " + json.dumps(entry, ensure_ascii=False, separators=(", ", ": "))
            for entry in entries
        )
        TARGET.write_text(f"[\n{lines}\n]\n", encoding="utf-8")
    print(f"{len(entries)} directories")


if __name__ == "__main__":
    main()
