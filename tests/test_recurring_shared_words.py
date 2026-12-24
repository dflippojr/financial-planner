"""Words #1029 added to the shared words, and the ones it left out on purpose. Synthetic data only."""

from importlib import import_module

import pytest

from finance.recurring_services import merchant_key
from finance.shared_words import SHARED_WORDS
from tests.recurring_reference_helpers import key_with_codes

before = import_module("finance.migrations.0106_recurring_series_reference_codes")

# Written out here and not read from SHARED_WORDS, so a word missing there fails.
ADDED = {
    "named in the issue": "inst apl goog cko sqc wpy crcd jewellers confectionery trading",
    "weekdays and periods": """
        weds weekday weekdays weekends wkly wkday wkend wknd weeks wks fortnight fortnightly months mth mths mthly
        mnthly bimonthly semimonthly qtr qtrs qtrly semiannual semiannually biannual biannually years yrs yrly hours
        hrs
    """,
    "company forms": """
        incorp corporations cmpny unltd limitada limitee ltee hldg hldgs groups grp assoc assocs assns associate
        associations ptnr ptnrs partnerships cooperatives coops foundations fdn trusts trdg
    """,
    "payment services": "gosq appl googl fbpay amz amznmktp amazonmktpl amazonmktplace",
    "card and bank words": """
        americanexpress crdt creditcards debitcards bankcards giftcards gifts wires bnk checks cheques chk chks chq
        chqs chkg svg svgs svng svngs saving accts acnt accnt acc atms wallets
    """,
    "transfers": "xfers xfrs tfr trf trfr trnsf trnsfr transferred etransfers etrnsfr",
    "payments": """
        pays pmnt pmnts paymnts billpymnt billpmnt billpaymnt billpayments epaymnt epymnt epmnt epayments autopaymt
        autopaymnt autopymnt autopmnt autopayments webpayments webpaymt webpaymnt webpymnt webpmnt onlinepay
        onlinepayments onlinepaymt onlinepaymnt onlinepymnt onlinepmnt mobilepayments mobilepmt mobilepymt
        mobilepymnt mobilepmnt cardpayments cardpmt cardpymt cardpymnt cardpmnt dirdep dirdeb dirdebit directdebits
        directdeposits dir autobilling automated
    """,
    "statement text": """
        purchased purc purchs prchs prchse invoices invc receipts rcpts recpt billed billings recurrent subscrip
        subscribe subscriber memberships mbr mbrs mbrshp mbrship installments instalments debited credited deposited
        withdrwl withdrawls withdrawn wthdrwl transactions trx trxn trnx txns trns terminals preauthorization
        preauthorisation preauthorize preauthorise preauths authorize authorise authorizations authorisations auths
        authd approve approvals appr holds charged chg chgs chrg chrgs int taxes surcharges refunds refunded rfnd
        rtn rtrn returned reversals reversed rvsl adjustments adj adjmt rebates rwd rwds balances bal statements
        stmt stmts stmnt swiped onl onln elec ext tele ecomm apps refs references refno refnbr refnumber nums nbrs
        numbers confirmed confirmations codes descr descrip descriptions memos batches signatures entries mrch
        mrchnt vendors vndr payees payers billers customers cstmr
    """,
    "shops": """
        storefronts str mkts mrkt mrkts mktpl mktplc marketplaces marts minimarts minimarket minimarkets supermarts
        hypermarkets cstore cstores groc greengrocers newsagency newsagencies bodegas foodmarts supercenters
        supercentres wholesaler wholesalers whse whsle warehouses retailer retailers depots plazas kiosks newsstands
        tobacconist tobacconists dispensaries pawnshop pawnshops pawnbroker pawnbrokers bookstores bookshops hdwe
        hdwr petshops petstore petstores gardencenter gardencenters gardencentre gardencentres nurseries jeweller
        jewellery jewelleries jewelries jeweler jewelery jwlry
    """,
    "food and drink": """
        butcheries patisseries delicatessens creameries dairies confectionary confectioneries confectioner
        confectioners cafeterias coffeehouses coffeeshops teas roaster roasteries taverns taprooms breweries
        brewpubs wineries lounges nightclubs grills restaurantes restrnt rstrnt trattorias bistros brasseries
        eateries steakhouses smokehouses barbeque barbeques barbecues pizzas pizzerias hamburger hamburgers
        taquerias cantinas buffets canteens caterer caterers juices doughnut doughnuts gelateria gelaterias
        icecreams bbqs fishmongers creperies tearooms teahouses
    """,
    "travel, fuel and lodging": """
        gasoline stn truckstops htl hostels lodges lodgings ste campgrounds campsites guesthouses airports marinas
        trains railways railroad railroads transport transportation buses cabs taxis ferries tollways transports
        travels tkt tkts prkg carparks tollway casinos tyre tyres washes carwashes
    """,
    "leisure, health and services": """
        gymnasium gymnasiums arenas stadiums pools barbershops massages pharm phcy phrmcy chemists drugstores hosp
        dentists doctors vets veterinarian veterinarians laboratories zoos aquariums playgrounds videos cleaner
        clnrs drycleaner laundrette laundrettes launderette launderettes laundromats laundries tailors tailoring
        libraries univ universities colleges academies acad daycares preschools churches ofc postage storages
        couriers deliveries dlvry agencies svc svcs srvc srvcs serv ctr ctrs cntr cntrs cntre
    """,
    "general words": "htm natl intnl",
}
ADDED_WORDS = [(category, word) for category, words in ADDED.items() for word in words.split()]

# Other spellings of listed words that a merchant plausibly trades under, alone or beside another listed word
# ("BOOK CLUB", "PET STORE").
LEFT_OUT = """
    days times quarters dates cos corps ent traders venture industry banks deb cred sav disc amer ppl inet
    nationwide nationals inter mobil mob points taps chips rev sig notes merchants trmnl nos spirit brewers jewel
    jewels game bowl sporting sta travelers travellers tix airways shoppers timber thrifty rent uni med book shoe
    toy pet flower noodle phones clothes brand lab labs suite motor automobile automobiles members sub tips
    appliance
""".split()


@pytest.mark.parametrize("category, word", ADDED_WORDS)
def test_two_mixed_names_after_an_added_word_keep_two_keys(category, word):
    first, second = merchant_key(f"{word} 4VEXOR"), merchant_key(f"{word} *9TARNS")
    assert first != second
    assert (first, second) == (key_with_codes(f"{word} 4VEXOR"), key_with_codes(f"{word} *9TARNS"))


@pytest.mark.parametrize("prefix", [
    "PAYPAL INST XFER ", "APL PAY ", "APL*", "GOOG*", "CKO*", "SQC*", "WPY*", "CRCD PUR ", "JEWELLERS ",
    "CONFECTIONERY ", "TRADING ", "AMZN MKTPL*", "ONLINE PMNT ", "TYRE CTR ",
])
def test_mixed_names_after_a_statement_prefix_stay_apart(prefix):
    assert merchant_key(prefix + "4VEXOR") != merchant_key(prefix + "9TARNS")


def test_every_word_added_since_0106_is_written_out_above():
    words = [word for _category, word in ADDED_WORDS]
    assert len(words) == len(set(words))
    assert set(words) == SHARED_WORDS - before.SHARED_WORDS
    assert before.SHARED_WORDS <= SHARED_WORDS


@pytest.mark.parametrize("word", LEFT_OUT)
def test_codes_after_a_word_that_may_be_a_merchants_name_are_still_dropped(word):
    assert merchant_key(f"{word} P3A1F2C9") == merchant_key(f"{word} K7Q2M4X8") == word


@pytest.mark.parametrize("name", [
    "BOOK CLUB", "PET STORE", "MOTOR CLUB", "AUTOMOBILE CLUB", "SHOE WAREHOUSE", "TOY STORE", "FLOWER SHOP", "THE LAB",
])
def test_a_name_made_of_general_words_still_groups_its_codes(name):
    assert merchant_key(f"{name} P3A1F2C9") == merchant_key(f"{name} K7Q2M4X8") == name.lower()
