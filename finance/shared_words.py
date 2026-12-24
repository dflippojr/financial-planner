"""Words many merchants share, which never name one: the fixed list behind merchant_key (#925).

A reference code is dropped from a merchant key only after a word that names
the merchant, so after one of these words a mixed name keeps its letters and
"APLPAY 4VEXOR" and "APLPAY 9TARNS" stay two merchants. The list cannot be
complete. A missing word can join two merchants whose names mix letters and
digits; a word too many only leaves charges grouped as they were before. So a
brand that also stands before other merchants' names (a wallet, card reader,
marketplace or delivery service, such as Apple or Google) belongs here, though
codes after that brand itself then stay ungrouped. A brand that only sells
under its own name does not.

After a change, bump DETECTION_VERSION and recompute the stored keys in a new
migration, as 0106 does with its frozen copy. Words of fewer than 3 letters
never name a merchant and need no entry.
"""

SHARED_WORDS_BY_CATEGORY = {
    "months": """
        january february march april may june july august september october november december
        jan feb mar apr jun jul aug sep sept oct nov dec
    """,
    "weekdays and periods": """
        monday tuesday wednesday thursday friday saturday sunday mon tue tues wed thu thur thurs fri sat sun
        day daily week weekly weekend biweekly month monthly quarter quarterly year yearly annual annually hour hourly
        date time today
    """,
    "company forms": """
        inc incorporated corp corporation corporate company companies llc llp lllp pllc plc ltd ltda limited
        unlimited gmbh mbh kgaa ohg sarl sas sasu eurl srl spa sprl bvba pty pte pvt proprietary private sdn bhd berhad
        oyj aps asa sro doo kft zrt jsc ojsc eirl lda dba holding holdings group enterprise enterprises partner partners
        partnership associates association assn cooperative coop foundation trust ventures industries brands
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
    """,
    "marketplaces and delivery services": """
        amazon amzn ebay etsy gumroad patreon eventbrite kickstarter gofundme
        doordash grubhub postmates ubereats eats seamless caviar instacart deliveroo justeat skipthedishes menulog
    """,
    "card networks and bank transfers": """
        visa mastercard mastercrd mcard amex american express discover maestro electron cirrus interlink pulse nyce
        unionpay jcb diners interac etransfer eftpos bpay sepa bacs chaps giropay sofort bancontact pix upi imps neft
        rtgs fedwire swift fednow ach eft wire bank banking card cards bankcard creditcard debitcard giftcard gift
        prepaid checkcard chkcard check cheque checking savings acct account accounts atm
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
    """,
    "small and general words": """
        the and for with from via your our you all new www com net org http https html
        usa international intl global worldwide national
    """,
}
SHARED_WORDS = frozenset(word for words in SHARED_WORDS_BY_CATEGORY.values() for word in words.split())
