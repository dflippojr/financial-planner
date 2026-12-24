import re
from collections import Counter

from django.db import migrations

MERCHANT_KEY_MAX_LENGTH = 200
# Frozen copies of shared_words.py and of recurring_services' two lengths as of this migration.
SHARED_WORDS_BY_CATEGORY = {
    "months": """
        january february march april may june july august september october november december
        jan feb mar apr jun jul aug sep sept oct nov dec
    """,
    "weekdays and periods": """
        monday tuesday wednesday thursday friday saturday sunday mon tue tues wed thu thur thurs fri sat sun
        day daily week weekly weekend biweekly month monthly quarter quarterly year yearly annual annually hour hourly
        date time today
        weds weekday weekdays weekends wkly wkday wkend wknd weeks wks fortnight fortnightly months mth mths mthly
        mnthly bimonthly semimonthly qtr qtrs qtrly semiannual semiannually biannual biannually years yrs yrly hours
        hrs
    """,
    "company forms": """
        inc incorporated corp corporation corporate company companies llc llp lllp pllc plc ltd ltda limited
        unlimited gmbh mbh kgaa ohg sarl sas sasu eurl srl spa sprl bvba pty pte pvt proprietary private sdn bhd berhad
        oyj aps asa sro doo kft zrt jsc ojsc eirl lda dba holding holdings group enterprise enterprises partner partners
        partnership associates association assn cooperative coop foundation trust ventures industries brands
        trading incorp corporations cmpny unltd limitada limitee ltee hldg hldgs groups grp assoc assocs assns
        associate associations ptnr ptnrs partnerships cooperatives coops foundations fdn trusts brand trdg
    """,
    "payment services, wallets and card readers": """
        paypal pypl venmo zelle cash cashapp apple applepay aplpay applpay aplepay google googlepay gpay googlewallet
        samsung samsungpay android androidpay garmin garminpay fitbitpay metapay facebookpay amazonpay amznpay shoppay
        shopify shopifypay wepay alipay wechat wechatpay weixin wallet masterpass paywave paypass clicktopay
        skrill neteller payoneer paysafe paysafecard wise transferwise revolut remitly xoom moneygram westernunion
        klarna affirm afterpay clearpay sezzle quadpay zip laybuy splitit
        square squareup stripe toast toasttab tst clover sumup zettle izettle worldpay vantiv adyen braintree
        authorizenet cybersource checkout fiserv elavon heartland bluesnap bluepay payu payflow paytrace paysimple
        paystack razorpay paytm phonepe flutterwave mollie sagepay opayo gocardless dlocal ebanx mercadopago pagseguro
        dwolla melio billcom intuit quickbooks shift spoton lightspeed paddle fastspring cleverbridge digitalriver
        verifone recurly chargebee xsolla lemonsqueezy
        apl goog cko sqc wpy gosq appl googl fbpay
    """,
    "marketplaces and delivery services": """
        amazon amzn ebay etsy gumroad patreon eventbrite kickstarter gofundme
        doordash grubhub postmates ubereats eats seamless caviar instacart deliveroo justeat skipthedishes menulog
        amz amznmktp amazonmktpl amazonmktplace
    """,
    "card networks and bank transfers": """
        visa mastercard mastercrd mcard amex american express discover maestro electron cirrus interlink pulse nyce
        unionpay jcb diners interac etransfer eftpos bpay sepa bacs chaps giropay sofort bancontact pix upi imps neft
        rtgs fedwire swift fednow ach eft wire bank banking card cards bankcard creditcard debitcard giftcard gift
        prepaid checkcard chkcard check cheque checking savings acct account accounts atm
        crcd americanexpress crdt creditcards debitcards bankcards giftcards gifts wires bnk checks cheques chk chks
        chq chqs chkg svg svgs svng svngs saving accts acnt accnt acc atms wallets xfers xfrs tfr trf trfr trnsf
        trnsfr transferred etransfers etrnsfr
    """,
    "payments, orders and statement text": """
        pay paid payment payments paymt paymts paymnt pymt pymts pymnt pymnts pmt pmts billpay billpayment billpaymt
        billpymt billpmt epay epayment epaymt epymt epmt autopay autopayment autopymt autopmt autodebit autodraft
        autobill auto automatic webpay webpayment webpmt webpymt onlinepayment onlinepmt onlinepymt mobilepay
        mobilepayment cardpayment cardpurchase directdebit directdep directdeposit directpay
        purchase purchases purch purchas purchse prch pur sale sales order orders ord invoice inv receipt rcpt
        bill bills billing recurring recur recurr recurrng reoccurring subscription subscriptions subscr subs
        membership member monthlypayment installment instalment debit debits dbt credit credits crd direct deposit
        deposits dep withdrawal withdrawals withdrawl withdraw wdl wdrl transfer transfers xfer xfr payroll
        preauth preauthorized preauthorised authorized authorised authorization authorisation auth approval approved
        pending posted hold charge charges fee fees interest tax tip surcharge refund return returns reversal
        adjustment rebate cashback reward rewards balance statement
        contactless tap chip swipe insert nfc signature pos pin point online mobile digital electronic internet external
        internal phone telephone tel web ecom ecommerce app ppd ccd ctx iat arc
        ref reference refnum number num nbr trace conf confirm confirmation code memo note description desc des indn
        tran trans transaction trn txn terminal term seq sequence batch entry orig origin
        merchant merch vendor payee payer biller customer cust
        inst pays pmnt pmnts paymnts billpymnt billpmnt billpaymnt billpayments epaymnt epymnt epmnt epayments
        autopaymt autopaymnt autopymnt autopmnt autopayments webpayments webpaymt webpaymnt webpymnt webpmnt onlinepay
        onlinepayments onlinepaymt onlinepaymnt onlinepymnt onlinepmnt mobilepayments mobilepmt mobilepymt mobilepymnt
        mobilepmnt cardpayments cardpmt cardpymt cardpymnt cardpmnt dirdep dirdeb dirdebit directdebits directdeposits
        dir autobilling automated purchased purc purchs prchs prchse invoices invc receipts rcpts recpt billed
        billings recurrent subscrip subscribe subscriber sub memberships members mbr mbrs mbrshp mbrship installments
        instalments debited credited deposited withdrwl withdrawls withdrawn wthdrwl transactions trx trxn trnx txns
        trns terminals preauthorization preauthorisation preauthorize preauthorise preauths authorize authorise
        authorizations authorisations auths authd approve approvals appr holds charged chg chgs chrg chrgs int taxes
        tips surcharges refunds refunded rfnd rtn rtrn returned reversals reversed rvsl adjustments adj adjmt rebates
        rwd rwds balances bal statements stmt stmts stmnt swiped onl onln elec ext tele ecomm apps refs references
        refno refnbr refnumber nums nbrs numbers confirmed confirmations codes descr descrip descriptions memos
        batches signatures entries mrch mrchnt vendors vndr payees payers billers customers cstmr
    """,
    "kinds of place": """
        store stores storefront superstore superstores shop shops shoppe shoppes shopping market markets marketplace mkt
        mktp mktplace mart minimart supermart supermarket supermarkets hypermarket convenience grocery groceries grocer
        grocers butcher butchers bakery bakeries baker bakers patisserie deli delis delicatessen creamery dairy farm farms
        cafe cafes caffe cafeteria coffee coffeehouse coffeeshop tea espresso roasters roastery
        bar bars pub pubs tavern taproom brewery brewing brewpub winery wine wines liquor liquors spirits lounge nightclub
        grill grille restaurant restaurants restaurante ristorante trattoria osteria bistro brasserie diner eatery
        steakhouse smokehouse barbecue bbq pizzeria pizza burger burgers taqueria cantina sushi ramen noodles buffet
        canteen kitchen kitchens catering food foods juice icecream gelato donut donuts bagel bagels sandwich sandwiches
        gas fuel fuels petrol petroleum station stations truckstop charging
        hotel hotels motel motels inn inns hostel resort resorts lodge lodging suites campground guesthouse
        gym gyms fitness club clubs sport sports studio studios yoga pilates arena stadium bowling golf pool
        salon salons barber barbers barbershop beauty nail nails spas hair massage
        pharmacy pharmacies drugstore drug drugs clinic clinics hospital medical dental dentist doctor optical vet
        veterinary laboratory
        theater theaters theatre theatres cinema cinemas movie movies museum museums gallery galleries zoo aquarium park
        parks playground film films media music video entertainment games gaming
        parking garage garages carpark toll tolls airport airline airlines marina train rail railway transit metro bus
        taxi cab ferry travel tickets ticket car cars autos automotive motors tire tires repair repairs wash carwash
        laundry laundromat cleaners cleaning
        bookstore bookshop books library school schools college university academy daycare preschool church
        hardware lumber garden gardens nursery florist florists flowers furniture electronics appliances clothing apparel
        shoes boutique boutiques jewelry jewelers toys pets petshop thrift outlet outlets mall malls plaza depot
        warehouse wholesale retail kiosk vending newsstand tobacco dispensary pawn
        office offices post postal shipping courier delivery storage agency rental rentals service services center
        centers centre centres
        bodega greengrocer newsagent newsagents butchery fishmonger creperie tearoom teahouse foodmart cream casino
        chemist optician opticians hospitals supercenter supercentre tailor drycleaners drycleaning campsite
        jewellers confectionery storefronts str mkts mrkt mrkts mktpl mktplc marketplaces marts minimarts minimarket
        minimarkets supermarts hypermarkets cstore cstores groc greengrocers newsagency newsagencies bodegas foodmarts
        supercenters supercentres wholesaler wholesalers whse whsle warehouses retailer retailers depots plazas kiosks
        newsstands tobacconist tobacconists dispensaries pawnshop pawnshops pawnbroker pawnbrokers bookstores
        bookshops book hdwe hdwr appliance clothes shoe toy pet petshops petstore petstores phones gardencenter
        gardencenters gardencentre gardencentres nurseries flower jeweller jewellery jewelleries jewelries jeweler
        jewelery jwlry butcheries patisseries delicatessens creameries dairies confectionary confectioneries
        confectioner confectioners cafeterias coffeehouses coffeeshops teas roaster roasteries taverns taprooms
        breweries brewpubs wineries lounges nightclubs grills restaurantes restrnt rstrnt trattorias bistros
        brasseries eateries steakhouses smokehouses barbeque barbeques barbecues pizzas pizzerias hamburger hamburgers
        taquerias cantinas noodle buffets canteens caterer caterers juices doughnut doughnuts gelateria gelaterias
        icecreams bbqs fishmongers creperies tearooms teahouses gasoline stn truckstops htl hostels lodges lodgings
        suite ste campgrounds campsites guesthouses airports marinas trains railways railroad railroads transport
        transportation buses cabs taxis ferries tollways transports travels tkt tkts prkg carparks tollway casinos
        automobile automobiles motor tyre tyres washes carwashes gymnasium gymnasiums arenas stadiums pools
        barbershops massages pharm phcy phrmcy chemists drugstores hosp dentists doctors vets veterinarian
        veterinarians lab labs laboratories zoos aquariums playgrounds videos cleaner clnrs drycleaner laundrette
        laundrettes launderette launderettes laundromats laundries tailors tailoring libraries univ universities
        colleges academies acad daycares preschools churches ofc postage storages couriers deliveries dlvry agencies
        svc svcs srvc srvcs serv ctr ctrs cntr cntrs cntre
    """,
    "small and general words": """
        the and for with from via your our you all new www com net org http https html
        usa international intl global worldwide national
        htm natl intnl
    """,
}
SHARED_WORDS = frozenset(word for words in SHARED_WORDS_BY_CATEGORY.values() for word in words.split())
# The words this migration brings in: the list without them is the one 0106 froze.
ADDED_WORDS = frozenset("""
    weds weekday weekdays weekends wkly wkday wkend wknd weeks wks fortnight fortnightly months mth mths mthly mnthly
    bimonthly semimonthly qtr qtrs qtrly semiannual semiannually biannual biannually years yrs yrly hours hrs trading
    incorp corporations cmpny unltd limitada limitee ltee hldg hldgs groups grp assoc assocs assns associate
    associations ptnr ptnrs partnerships cooperatives coops foundations fdn trusts brand trdg apl goog cko sqc wpy
    gosq appl googl fbpay crcd americanexpress crdt creditcards debitcards bankcards giftcards gifts wires bnk checks
    cheques chk chks chq chqs chkg svg svgs svng svngs saving accts acnt accnt acc atms wallets xfers xfrs tfr trf
    trfr trnsf trnsfr transferred etransfers etrnsfr inst pays pmnt pmnts paymnts billpymnt billpmnt billpaymnt
    billpayments epaymnt epymnt epmnt epayments autopaymt autopaymnt autopymnt autopmnt autopayments webpayments
    webpaymt webpaymnt webpymnt webpmnt onlinepay onlinepayments onlinepaymt onlinepaymnt onlinepymnt onlinepmnt
    mobilepayments mobilepmt mobilepymt mobilepymnt mobilepmnt cardpayments cardpmt cardpymt cardpymnt cardpmnt dirdep
    dirdeb dirdebit directdebits directdeposits dir autobilling automated purchased purc purchs prchs prchse invoices
    invc receipts rcpts recpt billed billings recurrent subscrip subscribe subscriber sub memberships members mbr mbrs
    mbrshp mbrship installments instalments debited credited deposited withdrwl withdrawls withdrawn wthdrwl
    transactions trx trxn trnx txns trns terminals preauthorization preauthorisation preauthorize preauthorise
    preauths authorize authorise authorizations authorisations auths authd approve approvals appr holds charged chg
    chgs chrg chrgs int taxes tips surcharges refunds refunded rfnd rtn rtrn returned reversals reversed rvsl
    adjustments adj adjmt rebates rwd rwds balances bal statements stmt stmts stmnt swiped onl onln elec ext tele
    ecomm apps refs references refno refnbr refnumber nums nbrs numbers confirmed confirmations codes descr descrip
    descriptions memos batches signatures entries mrch mrchnt vendors vndr payees payers billers customers cstmr
    jewellers confectionery storefronts str mkts mrkt mrkts mktpl mktplc marketplaces marts minimarts minimarket
    minimarkets supermarts hypermarkets cstore cstores groc greengrocers newsagency newsagencies bodegas foodmarts
    supercenters supercentres wholesaler wholesalers whse whsle warehouses retailer retailers depots plazas kiosks
    newsstands tobacconist tobacconists dispensaries pawnshop pawnshops pawnbroker pawnbrokers bookstores bookshops
    book hdwe hdwr appliance clothes shoe toy pet petshops petstore petstores phones gardencenter gardencenters
    gardencentre gardencentres nurseries flower jeweller jewellery jewelleries jewelries jeweler jewelery jwlry
    butcheries patisseries delicatessens creameries dairies confectionary confectioneries confectioner confectioners
    cafeterias coffeehouses coffeeshops teas roaster roasteries taverns taprooms breweries brewpubs wineries lounges
    nightclubs grills restaurantes restrnt rstrnt trattorias bistros brasseries eateries steakhouses smokehouses
    barbeque barbeques barbecues pizzas pizzerias hamburger hamburgers taquerias cantinas noodle buffets canteens
    caterer caterers juices doughnut doughnuts gelateria gelaterias icecreams bbqs fishmongers creperies tearooms
    teahouses gasoline stn truckstops htl hostels lodges lodgings suite ste campgrounds campsites guesthouses airports
    marinas trains railways railroad railroads transport transportation buses cabs taxis ferries tollways transports
    travels tkt tkts prkg carparks tollway casinos automobile automobiles motor tyre tyres washes carwashes gymnasium
    gymnasiums arenas stadiums pools barbershops massages pharm phcy phrmcy chemists drugstores hosp dentists doctors
    vets veterinarian veterinarians lab labs laboratories zoos aquariums playgrounds videos cleaner clnrs drycleaner
    laundrette laundrettes launderette launderettes laundromats laundries tailors tailoring libraries univ
    universities colleges academies acad daycares preschools churches ofc postage storages couriers deliveries dlvry
    agencies svc svcs srvc srvcs serv ctr ctrs cntr cntrs cntre htm natl intnl amz amznmktp amazonmktpl amazonmktplace
""".split())
EARLIER_SHARED_WORDS = SHARED_WORDS - ADDED_WORDS
MIN_MERCHANT_WORD = 3
MIN_REFERENCE_CODE = 4


def _cut(words):
    return " ".join(words)[:MERCHANT_KEY_MAX_LENGTH].rstrip()


def _key(description, shared_words):
    """A frozen copy of recurring_services.merchant_key as of this migration, for a given list of shared words."""
    words = []
    merchant_named = False
    for token in re.findall(r"[a-z0-9]+", description.casefold()):
        letters = re.findall(r"[a-z]+", token)
        mixed = bool(letters) and letters != [token]
        if mixed and merchant_named and len(token) >= MIN_REFERENCE_CODE:
            continue
        words += letters
        merchant_named = merchant_named or any(
            len(word) >= MIN_MERCHANT_WORD and word not in shared_words for word in letters
        )
    return _cut(words)


def _earlier_key(description):
    """The merchant as 0106 stored it."""
    return _key(description, EARLIER_SHARED_WORDS)


def _current_key(description):
    """The merchant with the longer list."""
    return _key(description, SHARED_WORDS)


def _choice(counts, stored):
    """The most common key; on a tie the stored one, then the one with the earliest charge."""
    most = max(counts.values())
    return stored if counts[stored] == most else next(key for key, count in counts.items() if count == most)


def _count_held(apps, stored, old_key, new_key):
    """New keys of the charges each series holds, counting only charges that carry its stored merchant."""
    counts = {}
    rows = (
        apps.get_model("finance", "RecurringSeriesMember")
        .objects.order_by("series_id", "transaction__transaction_date", "transaction_id")
        .values_list("series_id", "transaction__description")
    )
    for pk, description in rows.iterator(chunk_size=2000):
        found = counts.setdefault(pk, Counter())
        if old_key(description) == stored[pk]:
            found[new_key(description)] += 1
    return counts


def _count_own(apps, owner_id, wanted, old_key, new_key):
    """New keys of the owner's own charges by old key, for series with no charges left.

    Own accounts are those 0101 judged by: owned and kept, so not co-owned.
    A charge's earlier descriptions count only for a merchant no current one carries.
    """
    own = apps.get_model("finance", "Transaction").objects.filter(account__owner_id=owner_id).exclude(
        account__share_mode="co_owned"
    )
    history = apps.get_model("finance", "TransactionCorrectionHistory").objects.filter(
        field_name="description", transaction__in=own
    )
    found = {}
    for descriptions in (
        own.order_by("transaction_date", "pk").values_list("description", flat=True),
        history.order_by("pk").values_list("previous_description", flat=True),
    ):
        missing = wanted - found.keys()
        if not missing:
            break
        for description in descriptions.iterator(chunk_size=2000):
            key = old_key(description)
            if key in missing:
                found.setdefault(key, Counter())[new_key(description)] += 1
    return found


def _rekey(apps, old_key, new_key):
    Series = apps.get_model("finance", "RecurringSeries")
    rows = list(Series.objects.order_by("pk").values_list("pk", "person_id", "merchant_key"))
    stored = {pk: key for pk, _owner, key in rows}
    counts = _count_held(apps, stored, old_key, new_key) if rows else {}
    emptied = {}
    for pk, owner_id, key in rows:
        if pk not in counts and key:
            emptied.setdefault(owner_id, []).append((pk, key))
    for owner_id, series in emptied.items():
        own = _count_own(apps, owner_id, {key for _pk, key in series}, old_key, new_key)
        counts.update((pk, own.get(key)) for pk, key in series)
    changed = 0
    for pk, found in counts.items():
        key = _choice(found, stored[pk]) if found else stored[pk]
        if key != stored[pk]:
            # update() leaves updated_at and every other column alone.
            changed += Series.objects.filter(pk=pk).update(merchant_key=key)
    return changed


def apply_added_words(apps, schema_editor):
    """Recompute each stored merchant with the longer list of shared words (#1029).

    Only a merchant whose description has a mixed word that nothing but an
    added word named before changes: the mixed word may be the merchant's own
    name, so its letters are back in the key. As
    in 0106, a series takes the merchant its own charges now give, from those
    that carried the stored one, so a merged series keeps the merchant it had.
    A series with no charges is judged by its owner's own charges, and one
    whose stored merchant no charge carries is left alone. A series that held
    two merchants under one key takes the one with more of its charges, on a
    tie the earliest, and keeps every charge. Running it again changes nothing.
    """
    print(f"  recurring series merchants recomputed: {_rekey(apps, _earlier_key, _current_key)}")


def remove_added_words(apps, schema_editor):
    """The same with the two readings swapped, so the earlier version still finds each series' charges."""
    print(f"  recurring series merchants restored: {_rekey(apps, _current_key, _earlier_key)}")


class Migration(migrations.Migration):
    """Data only: recomputes RecurringSeries.merchant_key with the words #1029 added.

    No row is added, merged or deleted and no other column changes. Going back
    recomputes the form 0106 stored from the charges.
    """

    dependencies = [
        ("finance", "0106_recurring_series_reference_codes"),
    ]

    operations = [
        migrations.RunPython(apply_added_words, remove_added_words),
    ]
