"""Discoverable input contracts for business tools; payloads remain domain-owned."""


def obj(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


TEXT = {'type': 'string', 'minLength': 1}
CONDITION_OUTCOMES = ('SUPPORTED', 'PARTIAL', 'REFUTED', 'NOT_TRIGGERED', 'UNKNOWN')
THESIS_OUTCOMES = ('SUPPORTED', 'WEAKENED', 'REFUTED', 'UNRESOLVED')
BRIEF = {'view': {'type': 'string', 'enum': ['brief', 'work']}, 'key': TEXT,
         'paths': {'type': 'array', 'minItems': 1, 'maxItems': 64,
                   'description': 'Exact paths from the full context, work or public writing. '
                                  'For example ["work","previous","valuations","BTC_VALUE"].',
                   'items': {'type': 'array', 'items': {'type': ['string','integer']}, 'maxItems': 16}}}
TIME = {'type': 'string', 'format': 'date-time', 'description': 'Explicit ISO 8601 timestamp with timezone.'}
SCOPE = {'type': 'string', 'enum': ['PUBLIC', 'PERSONAL']}
VERSION = {'type': 'integer', 'minimum': 0}
BUSINESS_VERSION = {'type': ['integer', 'string'], 'minimum': 0,
                    'pattern': r'^v[0-9]{8}-(0[1-9]|[1-9][0-9]+)$',
                    'description': 'Use the original object and its vYYYYMMDD-NN edition (Japan time), or the exact stored integer. Use 0 for creation.'}
MARKET_BINDING = obj({'object_id':TEXT,'version':BUSINESS_VERSION,'digest':TEXT}, ['object_id','version','digest'])
LEAD_EXCERPT = obj({'path': TEXT, 'quote': TEXT}, ['path', 'quote'])
SPEC = obj({'kind': TEXT, 'object_id': TEXT, 'scope': SCOPE, 'product': {'type': ['string','null']},
    'observed_at': TIME, 'known_at': TIME, 'identified_at': TIME,
    'change_reason': TEXT, 'source_ref': TEXT, 'method_version': TEXT,
    'payload': {'type': 'object', 'description': 'Original typed business fields: region/history, hypothesis/forward window, plan/conditions, research/progress, or review/subject. No program inference of confirmation or fills.'},
    'active': {'type': 'boolean'}, 'review_at': {'type': ['string','null']},
    'purpose': {**TEXT, 'description': 'Required for an active analysis. Identify the current decision it informs.'},
    'valid_until': {'type': ['string','null'], 'description': 'End of current use. Required for an active analysis.'},
    'correction_of': BUSINESS_VERSION, 'outcome_review': TEXT,
    'dependencies': {'type': 'array', 'items': {'type': 'object', 'description':
        'ENTITY: type,kind,object_id,relation; BLOB: type,digest,relation; OBSERVATION: type,product,series,item_key,relation.'}}},
    ['kind','object_id','scope','observed_at','known_at','change_reason','source_ref','method_version','payload','dependencies'])

PARAMETERS = {
    'schedule.status': obj({}),
    'schedule.window': obj({}),
    'schedule.tick': obj({}),
    'schedule.claim': obj({'attempt_id':TEXT}, ['attempt_id']),
    'task.status': obj({'task_id':TEXT, 'revision': BUSINESS_VERSION}),
    'task.submit': obj({'task_id':TEXT,'issue_id':TEXT,'kind':TEXT,'phase':TEXT,
        'input_digest':TEXT,'release_id':TEXT,'evidence_ref':TEXT,'reason':TEXT,
        'reason_kind':TEXT,'scope':TEXT,'due_ms':VERSION,'namespace':TEXT},
        ['task_id','issue_id','kind','phase','input_digest','release_id','evidence_ref',
         'reason','reason_kind','scope','due_ms']),
    'task.assess': obj({'task_id':TEXT,'dependency_ready':{'type':'boolean'},
        'dependency_ref':TEXT}, ['task_id','dependency_ready','dependency_ref']),
    'task.start': obj({'task_id':TEXT,'attempt_id':TEXT,'release_id':TEXT,
        'claim_id':TEXT,'model':TEXT}, ['task_id','attempt_id','release_id']),
    'task.finish': obj({'task_id':TEXT,'attempt_id':TEXT,
        'outcome':{'type':'string','enum':['COMPLETE','FAILED','UNKNOWN']},
        'completion_ref':TEXT,'failure_kind':TEXT,'failure_ref':TEXT},
        ['task_id','attempt_id','outcome','completion_ref']),
    'task.reconcile': obj({'task_id':TEXT,'attempt_id':TEXT,
        'outcome':{'type':'string','enum':['COMPLETE','NOT_EXECUTED','UNKNOWN']},
        'evidence_ref':TEXT,'completion_ref':TEXT},
        ['task_id','attempt_id','outcome','evidence_ref']),
    'task.repair': obj({'task_id':TEXT,'input_digest':TEXT,'release_id':TEXT,
        'evidence_ref':TEXT,'verification_ref':TEXT,'reason':TEXT},
        ['task_id','input_digest','release_id','evidence_ref','verification_ref','reason']),
    'model.deep.status': obj({}),
    'model.defect.check': obj({'scope':TEXT}, ['scope']),
    'model.deep.claim': obj({'claim_id':TEXT,'issue_id':TEXT,'scope':TEXT,'phase':TEXT,'input_digest':TEXT,'model':TEXT},
                             ['claim_id','issue_id','scope','phase','input_digest']),
    'model.deep.finish': obj({'claim_id':TEXT,'outcome':{'type':'string','enum':['COMPLETE','FAILED','UNKNOWN','CANCELED']},
        'result_ref':TEXT,'failure_kind':TEXT,'failure_ref':TEXT},['claim_id','outcome']),
    'model.deep.reconcile': obj({'claim_id':TEXT,'outcome':{'type':'string','enum':['COMPLETE','FAILED','CANCELED']},
        'evidence_ref':TEXT,'result_ref':TEXT},['claim_id','outcome','evidence_ref']),
    'model.defect.open': obj({'scope':TEXT,'kind':TEXT,'signature':TEXT,'fault_digest':TEXT,'evidence_ref':TEXT,
                              'impact_ref':TEXT,'cause_ref':TEXT},
                              ['scope','kind','signature','fault_digest','evidence_ref']),
    'model.defect.resolve': obj({'fault_id':TEXT,'repair_digest':TEXT,'verification_ref':TEXT,'verification_status':TEXT,
                                 'correction_ref':TEXT},
                                 ['fault_id','repair_digest','verification_ref','verification_status']),
    'failure.get': obj({'document_key':TEXT, 'version': BUSINESS_VERSION}, ['document_key']),
    'failure.list': obj({'after':TEXT,'limit':{'type':'integer','minimum':1,'maximum':500}}),
    'failure.resolve': obj({'document_key':TEXT,'expected_digest':TEXT,'expected_version':BUSINESS_VERSION,
        'resolution_operation_id':TEXT,'reason':TEXT},
        ['document_key','expected_digest','expected_version','resolution_operation_id','reason']),
    'acceptance.start': obj({'release':TEXT}, ['release']),
    'acceptance.status': obj({}),
    'acceptance.inspect_run': obj({'run_ref':TEXT}, ['run_ref']),
    'acceptance.window': obj({'day':TEXT}, ['day']),
    'acceptance.record': obj({'day':TEXT,'review':{'type':'object','description':'Bound original node review from the later finished hourly task only.'},'checks':{'type':'object','description':'Explain actual_input, state_change and consumer_result for each of the nine criteria. Use PASS or FAIL. Native review-day binds its own evidence and roster. Only unobserved occasional criteria allow NO_OPPORTUNITY with natural_gap. Manual evidence requires stored refs and cli_mcp_runtime.native_roster from node_pipeline --day for runtime or delivery PASS. Only a manual replay can use REPLAY_ONLY with natural_gap.'}}, ['day','checks']),
    'acceptance.defect': obj({'reason':TEXT,'affected_days':{'type':'array','items':TEXT},'criteria':{'type':'array','items':TEXT}}, ['reason','affected_days','criteria']),
    'acceptance.verify_scope': obj({'run_ref':TEXT,'defect_index':VERSION,'scope':TEXT,'reason':TEXT},
                                   ['run_ref','defect_index','scope','reason']),
    'acceptance.repair': obj({'defect_index':VERSION,'release':TEXT,'reason':TEXT,
        'evidence_refs':{'type':'array','minItems':1,'items':{'type':'object'}},
        'preserve_window':{'type':'boolean','description':'Retain the original observation window. Required when recording verified and remaining scope under one defect.'},
        'verified_scope':{'type':'array','minItems':1,'items':TEXT,'description':'Named portions verified by the referenced actual evidence; a locked real-input content review is allowed when applicable.'},
        'remaining_scope':{'type':'array','items':TEXT,'description':'Named portions of the original defect not yet verified. They remain open under the same defect index.'}},
        ['defect_index','release','reason','evidence_refs']),
    'status': obj({}), 'storage.status': obj({}),
    'object.get': obj({'kind': TEXT, 'object_id': TEXT, 'scope': SCOPE, 'version': BUSINESS_VERSION, 'as_of': TIME,
                       'market_binding':MARKET_BINDING}, ['kind','object_id','scope']),
    'object.put': obj({'spec': SPEC, 'expected_version': BUSINESS_VERSION}, ['spec','expected_version']),
    'market.freeze': obj({'spec': SPEC, 'expected_version': BUSINESS_VERSION}, ['spec','expected_version']),
    'object.list': obj({'scope': SCOPE, 'kind': TEXT, 'product': TEXT, 'active': {'type': ['boolean','null']},
                        'market_binding':MARKET_BINDING,'limit': {'type':'integer','minimum':1,'maximum':500}, 'after': TEXT}, ['scope']),
    'object.history': obj({'kind': TEXT,'object_id': TEXT,'after': BUSINESS_VERSION,'market_binding':MARKET_BINDING,
                           'limit': {'type':'integer','minimum':1,'maximum':500}}, ['kind','object_id']),
    'conditions.due': obj({'scope': SCOPE,'at': TIME,'after': TEXT,'market_binding':MARKET_BINDING,
                           'limit': {'type':'integer','minimum':1,'maximum':500}}, ['scope']),
    'review.resolve': obj({'requirement': TEXT, 'resolution_ref': TEXT}, ['requirement','resolution_ref']),
    'prices.register': obj({'product': TEXT, 'identity_spec': obj({k:TEXT for k in ('market','symbol','product_type','quote_unit','source_identity')},
                             ['market','symbol','product_type','quote_unit','source_identity'])}, ['product','identity_spec']),
    'prices.ingest': obj({'product': TEXT, 'series': TEXT, 'interval_ms': VERSION, 'provenance': {'type':'object'},
        'rows': {'type':'array','minItems':1,'maxItems':10000,'items':obj({'item_key':TEXT,'observed_at':TIME,'known_at':TIME,'payload':{'type':'object'}},
                                                           ['item_key','observed_at','known_at','payload'])}},
        ['product','series','interval_ms','provenance','rows']),
    'prices.query': obj({'product':TEXT,'series':TEXT,'start':TIME,'end':TIME,'as_of':TIME,
                          'after':obj({'observed_ms':{'type':'integer'},'item_key':TEXT}, ['observed_ms','item_key']),
                          'limit':{'type':'integer','minimum':1,'maximum':10000}}, ['product','series','start','end','as_of']),
    'prices.products': obj({'after':TEXT,'limit':{'type':'integer','minimum':1,'maximum':500}}),
    'prices.repair_seller_references': obj({'after':TEXT,'limit':{'type':'integer','minimum':1,'maximum':500}}),
    'prices.repair_seller_knowledge': obj({'source_digest':TEXT}, ['source_digest']),
    'context.public': obj({'kind':TEXT,'product':TEXT,'limit':{'type':'integer','minimum':1,'maximum':500},'after':TEXT}),
    'context.personal': obj({'market_binding':obj({'object_id':TEXT,'version':BUSINESS_VERSION,'digest':TEXT}, ['object_id','version','digest'])}, ['market_binding']),
    'evidence.put': obj({'base64':TEXT}, ['base64']),
    'facts.project': obj({'market_binding':obj({'object_id':TEXT,'version':BUSINESS_VERSION,'digest':TEXT}, ['object_id','version','digest']),
        'fact_version':{'type':'object','description':'Exact sha256 mapping for all three confirmed local files.'},
        'items':{'type':'array','minItems':1,'maxItems':500,'items':obj({'object_id':TEXT,
            'category':{'type':'string','enum':['POSITIONS','OPERATIONS','TARGETS','PREFERENCES','CONSTRAINTS']},
            'fields':{'type':'object','description':'Confirmed values only. Unknown stays null or UNKNOWN; suggestions and derived risks belong to ALLOCATION.'},
            'source_refs':{'type':'array','minItems':1,'items':obj({'file':TEXT,'line_start':{'type':'integer','minimum':1},
                'line_end':{'type':'integer','minimum':1},'quote':TEXT}, ['file','line_start','line_end','quote'])}},
            ['object_id','category','fields','source_refs'])}}, ['market_binding','fact_version','items']),
}

OBJECT = {'type': 'object'}
OBJECTS = {'type': 'array', 'items': OBJECT}
STRINGS = {'type': 'array', 'items': TEXT}
CONDITION_LOOKUP = obj({'target': {**OBJECT, 'description': 'Use the exact target of a current check, '
                          'including explicitly retained predecessors. A past version alone does not authorize a check.'},
                        'condition_id': TEXT}, ['target', 'condition_id'])
THESIS_TEST = obj({'outcome': {'type': 'string', 'enum': ['SUPPORTED', 'REFUTED', 'UNRESOLVED']}, 'reason': TEXT},
                  ['outcome', 'reason'])
DECISION_RESULT = {
    'type': 'object',
    'description': 'Decision with conditions [{id,criterion,review_at,observation_end,close_at}]. '
                   'The criterion specifies the evidence and which choice changes. Use the final qualifying '
                   'observation and a separate deadline for obtaining and acting on it. '
                   'A changed condition may cite predecessor {target,condition_id,reason}; '
                   'retired_conditions uses the same references for deliberately ended questions.',
}
MARKET_RESULT = {
    **DECISION_RESULT,
    'description': DECISION_RESULT['description'] + ' Give explicit conditions:[] when no new timed test is justified. '
                   'Keep observable invalidations and consequences in findings.risks. '
                   'Distinguish the event, its transmission and what the current '
                   'asset price implies. Compare the primary path with its strongest economic alternative over the investment horizon. '
                   'On a continuing valuation keep only still useful pending conditions with their original id and clocks. '
                   'Use thesis_reviews for another observation. For an additional independent test supply '
                   'conditions[].distinct_test={against:prior condition id,kind:THRESHOLD|DIRECTION|PREMISE|FORECAST,difference}. '
                   'A separate FORECAST window requires its own observation_end. On revisions also cite predecessor with reason. '
                   'Identify a mechanism or valuation change before carrying an intraday observation into that horizon. '
                   'For an established cycle path supply primary or an alternative as {source,quote,implication}. '
                   'Use source=thesis/<key>/<field> and quote claim, driver or alternative from the bound thesis, or cite a selected public observation. Explain what it means at this price. '
                   'Reconcile factual claims in the implication with the dated assessments and crosscheck. '
                   'Separate BTC spot demand from reported US fund flows. Never author assessments.BTC_ETF. '
                   'Optional fund_flow={source:BLOB,dates:[YYYY-MM-DD],funds?:[tickers]} selects dated US$m rows '
                   'of one cited original. The service calculates totals, named sums, gaps and BTC_ETF. '
                   'If no original, omit it and discuss uncertainty without amounts. A sample is not a streak. '
                   'For an exact streak across named funds, bind fund_flow_window={funds:[tickers],source:BLOB} '
                   'to one cited headed Farside table including the preceding different date. '
                   'With active cycle theses bind each path to its premise; without a thesis use economic prose. Put confirmation levels and observation times in conditions. '
                   'Submit findings={markets:{BTC,SPX,NDX},opportunities,crosscheck,risks}. Each market and crosscheck '
                   'is {conclusion,reason}, opportunities is {conclusion,tradeoff}, risks is a list of '
                   '{source,condition,consequence,report?}. source identifies the affected judgement. Choose '
                   'conclusion, primary, alternative/<zero-based index>, value, assessment/BTC, assessment/SPX, '
                   'assessment/NDX or valuation/<exact submitted key>. Thesis sources belong to the scenario itself. '
                   'Use the decisive fact and explain its economic effect. Do not copy a market reason back into '
                   'the same assessment. Keep distinct dated observations there. Do not splice a whole multi-sentence '
                   'assessment, price_implication or sequence of monitoring steps into findings or scenarios. '
                   'Mark the decisive reader-facing risks report=true. Other research risks stay available for review. '
                   'Select the reader-facing risks explicitly when submitting several observations. '
                   'Give result.cross_market as [{markets:[...],primary,alternatives:[...],participation}]. Cover BTC, SPX, NDX once '
                   'per assessment; group markets with the same driver and include other relevant valuation/<name> entries. '
                   'For each group explain the pricing impact on the primary path and each alternative in order, and the cost '
                   'of participating versus waiting. Use their joint impact in the author’s scenario implications and participation decision. Keep individual group effects and the original '
                   'observations in assessments, valuations and conditions. The service derives value, crosscheck and invalidation. '
                   'Count overlapping cash-flow or discount-rate effects once. '
                   'In work mode only, valuations[name].reviewed is a nonempty string explaining why that '
                   'product premise holds. Only for reviewable names. Put all changes alongside reviewed. '
                   'Write each product valuation once in valuations[name] with '
                   'assessment (current-price judgement), basis (independent value comparison and downside), '
                   'evidence (exact references from this market), optional assets (defaults to name), value_zone '
                   'and condition_ids. If the same product still lacks a terminal estimate and switches between OPEN_RISK and '
                   'UNESTABLISHED, give a distinct risk_change string on that valuation. State what measured fact changed '
                   'the holding risk, or why the previous assessment was wrong. A missing terminal value cannot decide risk. '
                   'For valuations used to rank a monthly basket, write price_implication: what the dated buy price '
                   'requires, the remaining upside or downside, and what changes that comparison. '
                   'Record a relevant policy baseline once in rate_expectation={assets,as_of,baseline,evidence,'
                   'fed_funds?}. For a one-step path, fed_funds={contract_month,effective_on,known_at,price,effr_pct}; '
                   'later prices may corroborate the baseline separately. Include reference={source,quote}, '
                   'with the observed datum in both the frozen source and asset basis. '
                   'Form holding_case {state,horizon,observation:{source,quote},transmission,countercase} in applicable valuations. '
                   'The assessment is the conclusion weighing the competing explanations at the current price. '
                   'Use INTACT for ordinary volatility, IMPAIRED for observed uncompensated material impairment, '
                   'OPEN_RISK for a concrete unresolved material risk, UNESTABLISHED for absent evidence (observation may be null). '
                   'A calculated holding observation may use {source,metric,value} from the same h.inputs.calculated. '
                   'Use fund closes only for reference and adjusted returns only for comparison. For a per-share distribution use holding_case.observation = h.inputs(v).distributions[symbol] from the original ex-date. For gold opportunity cost, the original FRED real_yield object may be observation. '
                   'Otherwise observation is an original fact, transmission explains its durability, countercase weighs the strongest opposing evidence. '
                   'Review holding_values_to_assess for missing or expired values and holding_risk_values_to_assess for current estimates missing residual value. Recheck the original evidence and countercase. Keep unsupported residuals unpriced and explain what would resolve them in the premise or reuse reason. '
                   'For BNB, MINIMAXB and ZHIPUB check driver_requests for price, observed, missing and operating_test. '
                   'Assess whether the observed operating distance can realistically close and why. The server binds it. '
                   'Reported-period sensitivities cannot stand in for receipts, coin balances or forecasts. '
                   'Use null return_pct when risk compensation is unquantifiable and explain why in return_basis. '
                   'Zero tests cost parity only. Justify any positive percentage for its horizon. '
                   'value_drivers={facts:{driver:{source,quote,value?,unit?}},gaps:{driver:missing},test,'
                   'entry,return_pct,return_basis,cases?}. Copy the current public entry and cite its source. '
                   'When unavailable, supply price_gap. For a supported estimate give base/adverse/delayed '
                   'cases:{label:{basis,low:{driver:amount},high:{driver:amount}}}. The service computes ranges. '
                   'Use public holding_inputs and the issuer or network disclosures to estimate the holding values of crypto and the tokenized equity underlyings. For basket holdings freeze a common-horizon holding_estimate {asset,currency,horizon,horizon_days?,base,adverse,premise} in the public valuation. Give horizon_days for a measured calendar-day horizon, with estimated per-unit total values over the stated horizon and actual observed holding evidence. For OPEN_RISK assess risk_value and risk_basis independently with adverse <= risk_value <= base. Preserve supported combined downside and the premise. When using ranges.adverse, use adverse=low for the loss budget and retain the milder endpoint as high. Account for execution costs separately. For a research target give ideal_price, ideal_basis and valid_until. Preserve existing discount_ceiling as binding. Without a valuation give holding_value_gap and, only with independent bounds, holding_bounds={asset,currency,horizon_days,low,high,premise,valid_until}. For a common dated checkpoint replace horizon_days with checkpoint. Both entry paths respect policy hard limits and binding legacy ceilings. Use trading.book_quote for native offers; refresh an expired offer on the same frozen market immediately before sizing. '
                   'Use review.valuation_questions.gap_kind to distinguish MISSING_VALUE, EXPIRED and OPEN_RISK_UNPRICED. '
                   'Read by_asset and the exact request, condition IDs and cited result before commissioning more work. '
                   'Preserve existing work unless a new observation, horizon or decision assumption would change the result. '
                   'For unresearched_assets, revisit the observation '
                   'and transmission in holding_case, derive supported estimates or bounds, or open the material '
                   'unresolved question via trading.research before freezing. Financial statements are optional. '
                   'For a relative estimate supply holding_estimate.relative_terms={anchor,unit,source,quote,basis,base,adverse,risk_value?,delayed?,offset_basis?}. '
                   'Use an independent valuation key in this judgement, anchor/product units, one ratio per scenario and the same currency and horizon. '
                   'Omit calculated terminal amounts. Explain the matched history, supply and demand, sensitivity and risk transmission. '
                   'When only joint bounds are defensible use holding_value_gap and holding_bounds={asset,currency,valid_until,'
                   'premise,horizon_days or checkpoint,relative_terms:{anchor,unit,source,quote,basis,pairs:[{anchor_value,ratio,basis}]}}. '
                   'Cover both ends of the independent anchor range, under any open risk. Omit calculated low/high. '
                   'Joint after-fee outcomes are sensitivities and cannot fund a purchase. '
                   'For fund NAV comparisons give nav_comparison={market_at,nav_at} using the underlying valuation fixings, '
                   'or null when no same-time premium can be established. Do not price an asynchronous difference as a cost. '
                   'holding_estimate may supply ranges:{base:{low,high},adverse:{low,high},delayed?:{low,high},risk_value?:{low,high}}. '
                   'Support a central base inside its range with base_basis. Omitted scalar uses the lower bound only. Keep adverse at its lower bound. Delayed needs delay_basis. '
                   'share_terms may supply ranges in the underlying unit using the same observed rights and FX. '
                   'Optional share_terms.capital_cases keyed by base, adverse, risk_value?, delayed? uses '
                   '{enterprise_value,cash,debt,shares,convertibles,basis,source,quote} per case in common units. '
                   'Exclude separately modelled convertibles from debt and shares. Map each obligation ID to '
                   '{repayment} or {new_shares}, once. Use {} when none. Omit calculated per-share and per-token amounts. '
                   'checkpoint is an optional ISO timestamp specifying when these values apply, separate from holding_case.horizon for economic maturation. '
                   'Use a common checkpoint for basket aggregation, with explicit assumptions about value still unrealized at that point. '
                   'Use reference=null when a product comparison cannot be established. Spot decisions cite valuations covering their products. Propose substantive changes to named independent '
                   'cycle judgements in theses; unchanged judgements retain their exact references.',
}
# The portfolio and the hedge are adopted separately. Describe the actual
# proposal at each entry, even when a caller reads just one field schema.
PERSONAL_BASIS = (
    'Each result gives decision, reason, risk, opportunity_cost, valid_until (time with offset no later than market_valid_until), and conditions. '
    'Select distinct market_refs from work.market_keys. For UNRESOLVED state gap without assigning zero. '
    'Give unique condition ids, review_at within valid_until and before close_at, observation_end no later than close_at. '
    'When the policy includes account_view, bind result.account_effect {basis,assessment} to its basis and explain the effect of the scoped assets or coverage on this decision. '
    'Use account_view.holdings by underlying asset. Count native and same-asset Earn balances together once. '
    'Known BTC units establish BTC exposure even without a USDT mark or a known futures size. Use a frozen matching spot quote for a labeled estimate as needed. '
)
ALLOCATION_RESULT = {
    **DECISION_RESULT,
    'description': PERSONAL_BASIS +
                   'MONTHLY adds planned_date from policies and an amount if decided. '
                   'Use conditions [{id,review_of,review_at,observation_end,close_at,market_condition?}], omit criterion for monthly. For MONTHLY use [] or review_of=policy_date on its date or a frozen impaired/open valuation key. '
                   'Compare the budget, a justified partial amount and zero for the scheduled date. At full budget with a material risk give case_basis and risk_acceptance {reason,switch_when} for that amount. Lower amounts also require material_risk. With a selected amount give '
                   'comparisons including zero, smaller and full, runner_up_amount, price_basis and comparison_at_price '
                   '{holding_period,horizon,checkpoint,ranking_basis:{source,quote},switch_when,cases,gap?,research_amounts?,research_reason?}. Each case gives assumption, returns_pct keyed by every asset, cash_pct, cost_basis and either net_returns=true or costs keyed by every amount path. '
                   'Give checkpoint as an ISO timestamp with offset after the planned date in the basket policy calendar. '
                   'Give horizon as text including units, or omit to use holding_period. With a verified same-horizon gross price pair, matched_start selects one date from price_windows.samples instead of returns_pct. Provide costs and use the displayed number of days with its unit for horizon. The chosen comparisons item needs only amount. Other items need amount and reason. To show the selected minus runner-up net differences, mark the two relevant cases report_as=BASE and STRESS. Leave those numbers out of the rationale and explain any coverage gap. For an exception cite damage or a measured adverse holding risk '
                   'via ranking_basis={source:valuation/<name>,quote:full assessment}. For INTACT or OPEN_RISK '
                   'show loss on the cited leg and basket with covered stress or eligible net cases. '
                   'For bounded_stress_sources, both the leg and full basket stress upper bounds are negative. '
                   'Cite one such ranking_basis and compare the amounts with branches. Omit risk_tradeoff and departure_basis. '
                   'For matched_risk_sources use two different same-horizon matched_start dates, checkpoint and opposing net differences without risk_tradeoff. '
                   'Use branches:[{when,amount}] for any reversible risk departure. Put only the observable condition in when. Alternatively bind account_constraint={kind:FUNDING, FUNDING_GAP or CONCENTRATION,basis,reason} '
                   'to account_view when the reconciled funding or exposure independently changes the contribution. Write reason as the policy trade-off independently of scenario payouts. '
                   'Include timing_reason comparing the scheduled date, an in-month deferral and skipping. '
                   'DEFER needs defer_until and an in-month review from the plan date. If this assessment expires earlier, first review before expiry. '
                   'SKIP can use timing_reason as month_close_reason. Include why waiting until later in this month would not help. '
                   'Monthly funding_check COVERED or PROJECTED supports a forward amount. Payment and actual orders are distinct. '
                   'Never infer whether a prior recommendation was executed. Monthly UNRESOLVED has no amount or runner_up_amount. Compare zero this period, a defensible part and full in comparisons [{amount,reason}]. '
                   'Use opportunity_cost for a delay, gap and comparison_at_price {holding_period,switch_when,branches:[{when,amount}],partial_gap?} for missing evidence and re-entry. '
                   'Only economically unrankable items need exception:{asset,issue:VALUE/RIGHTS/PRINCIPAL/EXPOSURE/CONFLICT,tested,countercase,flip,next,review_at?,outcome?,if_clear:{more,less}}. With payment and exit assumed feasible, justify economically opposite outcomes for this exposure. A measured conditional amount without a supported preference remains a test. Omit review_at to recheck on expiry. For an earlier checkpoint use review_at. A future observed disclosure schedule or opening needs event_at with event_basis. Whichever comes first sets the next review. '
                   'A smaller CONTINUE or a deliberate WAIT may rank smaller incremental risk using risk_tradeoff:{why,countercase,flip,residual?} inside comparison_at_price or recovery. '
                   'Cite the OPEN_RISK with a measured adverse loss. A no-lot top-up may also cite a reference_drivers valuation with observed matched declines and a measured downside. '
                   'Weigh participation against that incremental loss. Test the unpriced share at break-even in residual. A full contribution with risk uses risk_acceptance. '
                   'Stress break-even is not a standing requirement. If a positive branch truly needs no loss under stress, '
                   'justify that size and exposure in risk_tradeoff.loss_reason or, for an open top-up, exception.loss_reason. '
                   'For pressure_review recompare the first lot with unused cash on the current terms. The flat_order and '
                   'base_adverse_crossover_pct under quoted_exit.loss_test assume a flat exit of unpriced assets only. '
                   'Review the competing case and use a distinct exception.outcome only if still unresolved. '
                   'A tie needs two observable branches with distinct measured amounts. If no part can be sized, supply partial_gap. Optional scenarios are full minus alternatives, with no report_as. '
                   'Use FUNDING only for a confirmed shortfall. Use FUNDING_GAP only for UNVERIFIED planning principal that changes the amount. '
                   'For product risk cite an OPEN_RISK, IMPAIRED or UNESTABLISHED group valuation in case_basis {source,quote} and explain material_risk. '
                   'For TOPUP policy sizing=AVAILABLE_CASH_PERCENT read topup_comparison:{} for the common base and eligible groups. '
                   'For measured WAIT/UNRESOLVED use books at group level with funding_basis and optional sizes:[{pct}]. '
                   'Only a separate offer with full original-weight legs uses basket_comparison and a priced comparison_pct. '
                   'Submit topup={groups:{basket_id:{decision,reason,reconsider_when?,gap?,watch?,pct?,books?,funding_basis?,sizes?,comparison_pct?,observation?,basket_comparison?,exclusion_basis?}},retention_reason}. '
                   'Use retention_reason for the investment trade-off. Available funds include verified redeemable Earn. Only cash.conditional_base can support additional conditional funding. '
                   'For discounted baskets give economics={thesis:INTACT|WEAKENED|IMPAIRED|PARTIAL|UNKNOWN,'
                   'value:ATTRACTIVE|INSUFFICIENT|BEFORE_COSTS|COVERED_ONLY|UNKNOWN,tradeoff} '
                   'and access={RIGHTS,CREDIT,EXIT}. Value may be omitted for measured gross or partial coverage. '
                   'PARTIAL needs observed and unestablished members in planning_screen.holding_evidence. '
                   'Only WEAKENED needs economics.thesis_review={source,reason}. Identify an observed OPEN_RISK '
                   'valuation of this group and explain the deterioration or prior mistake separately from the entry tradeoff. '
                   'Evaluate all observed cases. For residual access questions supply {gaps:[codes],assets?:[affected members]}. '
                   'Use work.product_observations and measured price cases for partial facts. Never submit a derived access status or infer title from a posted sale. '
                   'From work.product_evidence choose RIGHTS:TITLE/SEGREGATION/RETURN, CREDIT:OBLIGOR/SOLVENCY/PERFORMANCE, '
                   'EXIT:TRADING/REDEMPTION/CONVERSION. Keep applicable open routes separate. '
                   'The service preserves trading observations independently, never as conversion or redemption rights. '
                   'CREDIT means counterparty performance, never payment arrival. '
                   'VERIFIED or BLOCKED needs status,reason,recheck,source,quote,valid_until. '
                   'Omit direction. PAUSED requires identified impairment. Unknown input cannot establish WAIT. UNRESOLVED has no amount. Reserve only verified purchases. '
                   'For opportunity_basis=DISCOUNT_RECOVERY each group supplies recovery:{stance,basis?:{source,quote},now,wait_price,wait_evidence,condition_ids,review_ref?}. '
                   'BUY stance is VALUE or CONFIRMATION, WAIT stance is WAIT_PRICE, WAIT_EVIDENCE, PAUSED or REVALUE, and UNRESOLVED stance is UNRESOLVED. '
                   'For DISCOUNT_RECOVERY use the basket’s own registered criteria. For UNRESOLVED or deliberate WAIT with a measured risk_tradeoff and no dated test or watch, give recovery.condition_ids=[] plus recovery.reconsider_when as the observable change that would resolve this group. Explain the cost of waiting for price or evidence for the extra tranche independently of monthly switch_when. Other policies require reconsider_when. '
                   'BUY includes opportunity_id,tranche_id,reserve_until,size_reason,pct and executable basket_comparison with fees. Give recovery.loss_capacity={lower_usd,upper_usd?,basis}, minimum_edge_pct, discount_basis, scale_up_reason if a larger size exists and basket_tradeoff if above an ideal. Test principal after fees and joint losses including next tranche. '
                   'VALUE can be first assessed now. CONFIRMATION needs the registered watch and its later observation. For the same thesis keep opportunity_id, reprice a later cheaper quote and verify improved after-cost discount. Changed value needs increment_basis:{source,quote} and a value cut needs revaluation. '
                   'Review material changes with trading.review, judgement_change.source=basket/<basket_id> or the public valuation, then attach recovery.review_ref. '
                   'For measured BUY and WAIT include recovery.alternative_pct (0 for retaining cash or a different measured pct), tradeoff and staged. '
                   'Give paths or recovery.path_gap when comparing a purchase with waiting. For funded UNRESOLVED without current books still test a reference size and costs. If that too is unmeasurable explain why in recovery.path_gap. Use capacity for existing and combined stress plus next tranche. An alternate recovery.next_pct requires next_size_reason. With incomplete values, a voluntary WAIT may weigh measured risk and foregone upside in risk_tradeoff. To rule out entry on value instead use the measured upper bound or exclusion_basis with recovery.gap_effect. Pause impaired assets and reassess existing holdings. '
                   'When execution or exposure evidence is missing, UNRESOLVED can give size_reason, recovery.basis and recovery.conditional_pct without reserving cash. '
                   'A first-lot WAIT may also use quoted_exit.cash_comparison.drivers in recovery.basis, matching alternative_pct. '
                   'Explain signed adverse and countercase net differences to cents in risk_tradeoff.why, residual and countercase. '
                   'When cash_comparison.unpriced is present, the risk source is a separate priced leg. '
                   'For any cash_comparison with a remaining VALUE or CONFLICT exception, compare both signed net '
                   'differences from the first review in exception.outcome and countercase. '
                   'For a conditional preference under verified quoted fees, intact thesis, positive flat-exit BASE and larger stress exposure, '
                   'use UNRESOLVED without exception plus recovery.quoted_first={amount,more,less,balance}, recovery.basis and size_reason. '
                   'Cite the residual assets’ opposing observation keys in more and less, assess both differences in balance and size_reason. No reservation. '
                   'For a reference-only historical size comparison, use entry_test.purchase_costs.paired_net with isolated_net. '
                   'An economic preference for that first conditional amount can use UNRESOLVED plus recovery.reference_cash:{amount,asset,paired_with}, '
                   'the exact open-risk valuation in recovery.basis and size_reason instead of conditional_pct. No order or reservation. '
                   'For a genuine remaining conflict, cite exception.risk_cash with paired_with and an independent outcome. '
                   'For resolved_tests give recovery.reassessment, and for continued waiting a new basis and remaining_risk. '
                   'TOPUP conditions include criterion and review_of. For a discounted subset with unpriced members compare research:{discounted_assets,pct,basis,tradeoff,rule_review:KEEP|RECONSIDER|UNRESOLVED,new_weights?} in preview and adoption. '
                   'Read research_only.retain_unvalued, positive_subset, leave_out and no_later_fill. Positive contributions alone do not establish a discount. REFERENCE is indicative only. The service never allocates research cash. '
                   'For missing holding-risk values compare break_even.risk_gap with no_later_fill.incremental_risk_gap. These thresholds are sensitivities only. '
                   'Read attribution, entry_paths, research_only, outcomes, return_ranges_pct and combined exposure. Judge current participation versus waiting for price and waiting for evidence. '
                   'Read trading.personal.spot_comparisons. Use trading.book_quote {basket} for direct spot depth, including when missing_values prevents a terminal estimate. Pass the returned topup_comparison to trading.personal and the same books to adoption. Inspect attribution.missing_exit_break_even. Individual trading.book_quote sources for each direct USDC or USDT pair and run also work as books[asset]. Omit sizes first for automatically sized offers. '
                   'For direct US equities use books[asset] {asset,currency:USD,source,quote,price,rules?} after account binding. Native equity_info takes priority. Rendered USDC limits are indicative only. '
                   'For the published US equity ceiling cite fees.stock_notice and the matching dated fee table in fees.legs[asset] {currency:USD,source,quote,rate_pct,minimum}. '
                   'With books and fees inspect trade_band, net_after_exit and computed sizes first. Request funding_basis=CONDITIONAL to study unverified funding only. Use topup_comparison.groups with per-group pct,next_pct?,minimum_edge_pct,loss_capacity and the same books and fees for concurrent candidates. Cash yields are outside this mandate’s entry and size ranking. Unknown decisive value or funding is UNRESOLVED. '
                   'Use sizes:[{pct,cost_pct?,cost_basis?,horizon_days?}], books, fees and watch:{id,entry,cancel_when,valid_through}. For DISCOUNT_RECOVERY the service supplies cost_basis for a pct-only size with all direct books and current MAIN fees deducted from the received assets. Otherwise supply cost_basis, including for an alternative cost_pct. '
                   'Compare executable and conditional sizes separately. Assess value, holding risk and funding for each group. '
                   'For each proportional basket quote, give holding_value and risk_case.value in the frozen estimate currency. The bound dated FX marks translate those values to the executable quote currency. '
                   'Use the current proportional discount policy. Fixed reserves or an earlier first tranche cannot set the amount. '
                   'Against the last actual display, explain a revised holding thesis or restriction in that group’s reason or gap. '
                   'Opportunities give their chosen trade-off in reason and record its case_basis and incremental_value {at_price,concentration,switch_when}. Bind overlay conditions to their frozen valuation or contract assessment.',
}
HEDGE_RESULT = {
    **DECISION_RESULT,
    'description': PERSONAL_BASIS +
                   'For independent reassessment use conditions [{id,review_at,observation_end,close_at}]. '
                   'Omit criterion. Use the selected cycle or case basis for an independent trigger. If there is no basis, supply review_of from market_refs. '
                   'For a linked market_condition cite its underlying valuation as review_of in market_refs. '
                   'Use main holdings once, frozen research and the current BTCUSDT-PERP decision book. Supply hedged_assets (underlying symbols), exposure_basis (a frozen source and quote for each non-BTC hedge constituent), '
                   'direction_comparison maps each action in work.hedge.directions directly to its own net trade-off string. Flat KEEP/INCREASE, held or uncertain also REDUCE/EXIT. LAST_VERIFIED and UNKNOWN need conditional_actions keyed ABSENT and PRESENT with decision and reason. '
                   'Give the decisive tradeoff in each reason. The service renders the main-account observation, time, premise, action, comparisons and expiry separately. '
                   'Use unit_assessment {horizon,cycle_basis,costs,reassess_when,protection,decision_quote or quote_gap,scenarios?,switch_prices?}. Use a work.cycle_evidence citation {source,quote} or another selected independent passage. Include the root source in market_refs. '
                   'Omit basis and current_price. The service binds the closed quote/BTCUSDT-PERP from the frozen market. Supply trading.book_quote source as decision_quote, or explain quote_gap instead and omit NOW. '
                   'For a confirmed flat position and KEEP select report_focus={reason,reassess_when}. '
                   'Use complete sentences from reason or direction_comparison.KEEP and from risk respectively. '
                   'Omit only if reason is already an exact passage in KEEP and the entire risk is suitable for display. '
                   'Give prospective switch_prices as {price,direction} with UP above the decision ask or DOWN below the bid. Match reassess_when and report_focus to this book. Reassess a level already reached. Plain prices remain valid for priced continuation/rebound scenarios and unambiguous levels. '
                   'protection={alternative,bear,reduce_spot,hedge,scale,release,recent_low?,until,gap?,partial_cover_btc?}. '
                   'until is the future ISO 8601 end including timezone, separate from horizon text. '
                   'Select alternative as one other feasible action code. Write the comparison in direction_comparison. For REDUCE with verified BTC exposure and order book compare a partial_cover_btc within the uncommitted short and ask depth. For the same window compare CONTINUATION strictly below both recent_low and bid, '
                   'REBOUND strictly above ask, or explain missing estimates in gap. With quote_gap use the research price for both sides. Optional RETEST is exactly recent_low. Omit exit_price on RETEST or supply that exact price. Use role, spot_change and spot_sale_cost on these scenarios. '
                   'Leave unknown spot_change null. With verified BTC exposure the service computes basis_sensitivity after adoption. It compares unchanged perpetual-minus-spot basis and the P&L shift per unit increase. Do not submit it as input. Keep it conditional. '
                   'Horizon explains how long the remaining downside risk requires protection and what can end it; reassess_when '
                   'identifies the next independent check. Same-window scenarios contain {case,role,exit_price,funding,fees_slippage,spot_change?,spot_sale_cost?,hold_cost_difference?} per BTC. '
                   'case names the scenario and never substitutes for role. Closing cost difference is future minus current. Use null for unknown costs, including fees_slippage when only taker commission is known. '
                   'REDUCE specifies cover_timing NOW, AT_ZONE or ON_SIGNAL. NOW needs an observed short, both order scopes and a verified partial amount within current ask depth. If the position is unknown compare both branches without NOW or size.',
}
PERSONAL_BINDINGS = {'subject': TEXT, 'expected_version': BUSINESS_VERSION, 'policy_basis': TEXT,
                     'market_refs': STRINGS, 'evidence': OBJECTS}
PERSONAL_REQUIRED = ['subject', 'expected_version', 'policy_basis', 'market_refs', 'result', 'evidence']
ALLOCATION_PROPOSAL = obj({
    **PERSONAL_BINDINGS, 'result': ALLOCATION_RESULT,
    'notification': {**OBJECT, 'description': 'Report a material allocation change with reason and its original evidence.'},
}, PERSONAL_REQUIRED)
CLOUD_REVIEW = obj({
    'source': {**obj({'channel': {'type': 'string', 'enum': ['RISK', 'WEEKLY', 'ASIA', 'HOURLY', 'DAILY']},
                      'task_id': TEXT, 'conversation_id': TEXT, 'message_id': TEXT,
                      'run_id': TEXT, 'completed_at': TIME, 'partial': {'type': 'boolean'},
                      'report_id': TEXT, 'record_ref': TEXT, 'activity_minute': TEXT}, ['channel', 'partial']),
               'oneOf': [{'required': ['task_id', 'conversation_id', 'run_id', 'completed_at']},
                         {'required': ['report_id', 'record_ref', 'activity_minute'],
                          'properties': {'channel': {'enum': ['HOURLY', 'DAILY']}}}],
               'description': 'Use the native run and completion time, or the actual linked receipt and displayed '
                              'JST minute (YYYY-MM-DDTHH:MM+09:00) for a private activity lacking native run details.'},
    'difference': TEXT, 'preference': TEXT,
    'disposition': {'type': 'string', 'enum': ['ADOPT', 'MAINTAIN', 'PENDING']},
    'basis': TEXT, 'recheck_when': TEXT,
}, ['source', 'difference', 'preference', 'disposition', 'basis', 'recheck_when'])

TRADING_FIELDS = {
    'book_quote': ({'sell': {'const': True, 'type': 'boolean', 'description': 'Only to compare an existing direct spot balance, including an unvalued holding. '
                              'Bind the main account, confirm capacity, then supply symbol and sell=true.'},
                    'symbol': TEXT, 'levels': {'type':'integer','minimum':1,'maximum':5000},
                    'fund_quotes': {'type': 'array', 'minItems': 1, 'items': TEXT,
                        'description': 'Distinct USD symbols in the current personal fund_quote_groups after market '
                                       'and account binding. Request alone. Each item has its own book or gap.'},
                    'research_quotes': {'type': 'array', 'minItems': 1, 'maxItems': 16,
                        'description': 'Public comparison before market adoption only. Request separately from other fields. '
                                       'One original per symbol. Check gaps separately. Use currency USD for a listed '
                                       'equity, or a complete spot pair with optional levels.',
                        'items': obj({'symbol': TEXT, 'currency': {'type': 'string', 'enum': ['USD']},
                                      'levels': {'type': 'integer', 'minimum': 1, 'maximum': 5000}}, ['symbol'])},
                    'funding_basket': {**TEXT, 'description': 'Only for a chosen stablecoin conversion after account binding. '
                                       'Name the active basket with the actual stablecoin symbol to include its missing '
                                       'fee in the next signed read. Omit for indicative quotes.'},
                    'basket': {**TEXT, 'description': 'Instead of symbol, supply one active spot_comparisons key alone. '
                               'For complete quotes book_valid_until is the first leg expiry, subject to replacement. '
                               'Check gaps before passing topup_comparison to trading.personal.'},
                    'currency': {'type':'string','enum':['USD']}, 'comparison': OBJECT}, []),
    'open': ({'market': OBJECT, 'bstocks': OBJECT, 'fund_histories': OBJECT, 'holding_histories': OBJECT,
              'refresh_of': {**OBJECT, 'description': 'Host-only. Exact previous public receipt before adoption.'}}, ['market']),
    'public': ({**BRIEF, 'btc_window': {**OBJECT, 'description': 'Closed public BTC source intervals via the native host.'},
                'condition': {**CONDITION_LOOKUP, 'description': 'Read the sources array by digest via trading.source. '
                    'prior_review, origin and target matches have separate provenance. Use native sources only. '
                    'A filtering error is not a source failure.'}, 'forecast': OBJECT, 'comparison_version': BUSINESS_VERSION, 'forecast_history': obj({'after': TEXT, 'limit': VERSION}),
                'source_history': obj({'version': {**BUSINESS_VERSION, 'description':
                    'Use work.source_index.market.version only while current. No earlier versions. '
                    'Filter by host or match for usable cited sources and registered_only receipts.'},
                    'host': {**TEXT, 'description':
                    'Exact source hostname from that source_index. Combine with match to narrow results.'},
                    'match': {**TEXT, 'minLength': 2, 'maxLength': 120, 'description':
                    'Literal fragment of an original title or URL. Resolve its actual evidence digest with trading.source.'}},
                    ['version']),
                'thesis_history': obj(
        {'key': TEXT, 'version': BUSINESS_VERSION, 'as_of': TIME, 'after': BUSINESS_VERSION,
         'stream': {'type': 'string', 'enum': ['THESES', 'REVIEWS', 'RECAPS']},
         'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}}, ['key'])}, []),
    'personal_ready': ({
        'baskets': {**STRINGS, 'description': 'Active cash baskets to check for unexpired same-run books.'},
        'fund_groups': {**STRINGS, 'description': 'Selected monthly groups to check for current same-run USD fund quotes.'},
        'protection_book': {'type': 'boolean', 'description': 'Latest unused BTCUSDT-PERP decision quote under 60 seconds old '
                            'for the bound market, policy and account. Never a dispatch quote.'}}, []),
    'import_accounts': ({}, []),
    'review_public_baseline': ({'base_report_id': TEXT, 'items': OBJECT, 'previous_review_id': TEXT}, ['base_report_id', 'items']),
    'personal': ({**BRIEF, 'condition': CONDITION_LOOKUP, 'followup': OBJECT,
                  'basket_books': {**STRINGS, 'minItems': 1, 'maxItems': 16, 'description':
                      'With view=work and its exact key only. Read existing unexpired books for selected active '
                      'spot baskets on the same market and account. This never requests a quote.'},
                  'review_reports': {'const': True, 'type': 'boolean',
                                     'description': 'After market and account binding match the displayed report, record_ref and receipt_checked_at. A PRIVATE_PAGE proves display only, never independent assistant review.'},
                  'source_history': obj({'subject': {**TEXT, 'description': 'Current plan only. Supply host or match. '
                                               'There is no historical pagination.'},
                                          'host': TEXT, 'match': {**TEXT, 'minLength': 2,
                      'maxLength': 120, 'description': 'After account binding, select by exact host or by a literal '
                          'title/URL fragment. Use trading.source to check the scope and date of the cited original.'}},
                      ['subject']),
                  'spot_sale': obj({'asset': TEXT, 'quantity': {**TEXT, 'description':
                      'Exact units, or FREE to compare free spot units rounded down to the lot step. '
                      'Only explicit units can enter a reduction. A break-even price is not a holding estimate.'},
                      'currency': TEXT,
                      'book': {**OBJECT, 'description': 'Latest personal book_quote source with sell=true for the spot pair, after the account check. '
                               'Prices a proposed sale against direct free units, open orders, bid depth and verified seller fees. '
                               'No transfer, redemption, order or proceeds in the budget.'}}, ['asset', 'quantity', 'currency', 'book']),
                  'monthly_comparison': obj({'subject': TEXT, 'amounts': STRINGS, 'research_amounts': OBJECT,
                      'evidence': {**OBJECTS, 'description': 'Direct spot book sources for this market and run. '
                                   'Omit when unavailable to compare policy amounts with an explicit quote gap. Include verified sources in the decision.'}}, ['subject']),
                  'performance': obj({'from_at': TIME, 'to_at': TIME, 'grouped': {'type': 'boolean',
                      'description': 'Group related delivered revisions, retaining each original reference and deadline.'},
                      'timing': {'type': 'string', 'enum': ['PROTECTION', 'REVIEW_PROXY'],
                          'description': 'HEDGE only. Separate explicit protection horizons from legacy review clocks.'},
                      'kind': {'type': 'string',
                      'enum': ['MONTHLY', 'TOPUP', 'HEDGE', 'SPOT'],
                      'description': 'Use SPOT separately for delivered holdings. The default covers the three member types.'},
                      'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}},
                      ['from_at']),
                  'topup_comparison': obj({'groups': OBJECT, 'funding_basis': TEXT, 'loss_capacity': OBJECT, 'basket': TEXT, 'research': OBJECT, 'paths': OBJECTS, 'sizes': OBJECTS, 'books': OBJECT, 'fees': OBJECT, 'decision_case': TEXT, 'pct': TEXT, 'amount': TEXT, 'market_refs': STRINGS, 'reduced_amount': TEXT, 'cost_pct': TEXT,
                                           'cost_basis': TEXT, 'horizon': TEXT, 'horizon_days': VERSION,
                                           'comparison_amount': TEXT, 'basket_comparison': OBJECT}), 'hedge_only': {'type': 'boolean'},
                  'operation_records': {'type': 'boolean', 'description': 'Read original records for explicit execution or policy reconciliation.'}}, []),
    'bind_policy': ({}, []),
    'feedback': ({'decision_id': TEXT, 'before_report_id': TEXT, 'writing_inputs': {'type': 'boolean'},
                  'attempt': {**obj({'report_id': TEXT, 'attempt_id': TEXT}, ['report_id', 'attempt_id']),
                              'description': 'Separately read this run’s exact {report_id,attempt_id} after market freeze. Active readback includes frozen body and body_hash. Completed returns status and timestamps. Never authorizes a send.'},
                  'receipt_links': {'type': 'boolean', 'description': 'Read only this run’s confirmed displays, including earlier reports reconciled here. Request separately.'},
                  'publication_notices': {'type': 'boolean', 'description': 'Verify notices of private pages confirmed in this run. Read separately. No new dispatch grant.'},
                  'risk_seed_inputs': {'type': 'boolean'}, 'public_writing_inputs': {'type': 'boolean'}}, []),
    'assess_feedback': ({'outcome': {**TEXT, 'description': 'For SILENT, keep the returned silent_hedge.summary in '
                                    'the private run conclusion with its original observation time, conditions and '
                                    'expiry. A silent review is not a delivered report. For EVIDENCE_LIMITED after '
                                    'a current comparison, identify the actual dependency in evidence_limit. A due '
                                    'follow-up count alone is not a limit on a live decision.'},
                         'reason': TEXT, 'evidence': OBJECTS,
                         'evidence_limit': obj({
                             'subject': {**TEXT, 'description': 'Current market, spot, portfolio, report, existing-position or an adopted member key.'},
                             'missing_fact': TEXT, 'possible_change': TEXT, 'next_check': TEXT},
                             ['subject', 'missing_fact', 'possible_change', 'next_check']),
                         'history_review': obj({'basis': TEXT, 'combined_effect': TEXT,
                             'comparisons': {'type': 'array', 'minItems': 1, 'items': obj({
                                 'groups': {'type': 'array', 'minItems': 1, 'items': VERSION, 'uniqueItems': True},
                                 'if_supported': TEXT, 'if_refuted': TEXT, 'unchanged_because': TEXT},
                                 ['groups', 'if_supported', 'if_refuted', 'unchanged_because'])}},
                             ['basis', 'comparisons', 'combined_effect']),
                         'unchanged_monthly_sources': {'type': 'array', 'minItems': 1, 'items': obj({
                             'basis': OBJECT, 'reason': TEXT}, ['basis', 'reason']),
                             'description': 'Only reviewed source_review.binding entries with a specific explanation '
                             'of unchanged risk, switch conditions and relative cash choice.'},
                         'reopen_spot_risk': {'type': 'boolean', 'description': 'Explicitly withdraw this run’s '
                             'unchanged finding for the same report, portfolio and market. Explain in the report reason.'},
                         'unchanged_spot_risk': obj({'base_report_id': TEXT, 'portfolio': OBJECT, 'reason': TEXT},
                                                    ['base_report_id','portfolio','reason'])},
                        ['outcome','reason','evidence']),
    'source': ({'digest': TEXT, 'digests': {'type': 'array', 'items': TEXT, 'maxItems': 16},
                'project_macro': {'type': 'boolean', 'description': 'For digests only. Read the original macro tables '
                                  'by their exact request and dates. Other records remain unchanged.'},
                'spot_utc_day': {**TEXT, 'description':
                'For a registered Binance spot daily kline, calculate turnover and net taker buying in quote units '
                'for one closed UTC day (YYYY-MM-DD). Omit for the unchanged original.'},
                'macro': {**OBJECT, 'description': 'Read the original FRED dates, FOMC transcript, EFFR table or CME_FED_FUNDS bulletin.'}},
               []),
    'research_result': ({'object_id': TEXT, 'version': BUSINESS_VERSION, 'digest': TEXT}, ['object_id','version','digest']),
    'evidence': ({'source': TEXT, 'url': TEXT, 'observed_at': TIME, 'retrieved_at': TIME, 'content': TEXT},
                 ['source', 'url', 'observed_at', 'retrieved_at', 'content']),
    'market': ({'evidence': {**OBJECTS, 'description': 'After public research finishes, check trading.public '
                    'review.valuation_research_to_compare before freezing. Compare the original conditions and '
                    'cite the exact RESEARCH entity here and in each affected product valuation. On reuse, cite '
                    'it here and explain why the judgement holds.'},
                'result': MARKET_RESULT, 'expected_version': BUSINESS_VERSION,
                'work': {**TEXT, 'description': 'The changes.key of the public worksheet. Supply newly assessed '
                         'fields and one entry per applicable valuation. In REBUILD use work.valuation_facts only as '
                         'observations and submit full new assessments. Only for work.valuation_review.reviewable '
                         'give reviewed as a reason string plus changed sibling fields. Author the new scenarios, '
                         'findings and live windows.'},
                'market': OBJECT, 'reason': TEXT,
                'thesis_reviews': {**OBJECT, 'description':
                    'Key by the original cycle subject. Each review gives observed_response, reason and outcome '
                    '(' + ', '.join(THESIS_OUTCOMES) + '). With work, target is bound to the original thesis. '
                    'If supplied it must match. Include prior_review when another review arrived after open. '
                    'Except UNRESOLVED use later dated evidence. REFUTED requires revising the thesis. '
                    'For counterevidence use an array of {id,finding,evidence,impact,review_at,observation_end,close_at}. '
                    'Use a future review for a new event. Preserve existing windows. Resolve a live id via resolved[id] '
                    'with the actual reason.'},
                'condition_reviews': {**OBJECTS, 'description': 'An empty list records no reviews. See review.unchecked_market_conditions for distinct due '
                    'targets and market_review_progress for prior outcomes. Use review.updated_sources to locate '
                    'later originals. fund_flow_changes compares shared ETF rows by economic date, not outcomes. '
                    'Submit individually evidenced '
                    'public reviews with a new result or KEEP reviews with the exact reused market. '
                    'Each has target, condition_id, outcome, explanation, evidence and optional impact, judgement_change '
                    'or next_review_at. Outcome must be one of ' + ', '.join(CONDITION_OUTCOMES) +
                    '. Reviews are applied before adoption and share its transaction.'},
                'forecast_comparisons': {'type': 'object', 'description': 'Per market slug give conclusion, reason, '
                    'same_information and optional probability and evidence. Supply its original forecast reference '
                    'to revise on new evidence without taking a quote.'},
                'notification': OBJECT, 'public_copy': OBJECT}, ['evidence']),
    'forecast': ({'terms': OBJECT, 'outcome': TEXT, 'prediction': TEXT, 'basis': TEXT, 'invalidation': TEXT,
                  'seen_odds': {'type': 'boolean'}, 'evidence': OBJECTS, 'cutoff': TIME, 'probability': {'type': 'array'},
                  'review_at': TIME, 'close_at': TIME, 'impact': TEXT},
                 ['terms', 'outcome', 'prediction', 'basis', 'invalidation', 'seen_odds', 'evidence',
                  'review_at', 'close_at', 'impact']),
    'forecast_quote': ({'forecast': OBJECT, 'receipt': OBJECT, 'failure': TEXT}, ['forecast']),
    'forecast_settle': ({'forecast': OBJECT, 'receipt': OBJECT, 'official_receipt': OBJECT, 'evidence': OBJECT, 'observed_value': TEXT,
                         'official_outcome': TEXT, 'reason': TEXT}, ['forecast', 'receipt']),
    'thesis_recap': ({'target': OBJECT, 'expected_version': BUSINESS_VERSION, 'direction': THESIS_TEST,
                      'mechanism': THESIS_TEST, 'timing': THESIS_TEST, 'lesson': TEXT, 'evidence': OBJECTS},
                     ['target', 'expected_version', 'direction', 'mechanism', 'timing', 'lesson', 'evidence']),
    'hedge_advice': ({**PERSONAL_BINDINGS, 'result': HEDGE_RESULT, 'public_review_basis': TEXT,
                      'notification': {**OBJECT, 'description': 'Use scope=DIRECTION only for an ordinary update of the '
                                       'original short direction. For a material risk change use reason and change with '
                                       'base_report_id,path,before,after,impact=RISK against hedge.displayed.'},
                      'entry_reference': {**TEXT, 'type': ['string', 'null'],
                                          'description': 'Send the current hedge policy entry_reference.revision '
                                                         'when present. Otherwise omit this field or use null.'}},
                     PERSONAL_REQUIRED),
    'portfolio_decision': (
        {'expected_version': BUSINESS_VERSION, 'market': OBJECT,
         'revision': obj({'kind': {'type': 'string', 'enum': ['NEW_EVIDENCE', 'CORRECTION']},
                          'reason': {**TEXT, 'description': 'Same run only. Identify the new evidence or the actual prior mistake.'},
                          'impact': {**TEXT, 'description': 'Which decision or report needs revision, and why.'}},
                         ['kind', 'reason', 'impact']),
         'cloud_reviews': {'type': 'array', 'items': CLOUD_REVIEW,
                           'description': 'Compare each newly verified original once. Give the independent choice, '
                           'verified evidence, limits, impact and reversal condition. For MAINTAIN, name the point '
                           'checked even when there is no material difference. No raw messages or account data.'},
         'conclusion': {**TEXT, 'description': 'One short reader-facing preferred action. Verified member amounts and dates are bound by the service.'},
         'choice': obj({**{k: TEXT for k in ('reason', 'alternative', 'opportunity_cost', 'switch_when')},
                        'risk': {**TEXT, 'description': 'Decisive risk, actual portfolio impact and why a response '
                                 'is or is not needed now. If uncertain give the deciding gap. Do not invent a trade.'},
                        'response_needed': {'type': ['boolean', 'null'], 'description': 'Independent judgement based on '
                                            'actual holdings and current evidence. Not inferred from a trading decision.'}},
                       ['reason', 'alternative', 'opportunity_cost', 'risk', 'response_needed', 'switch_when']),
         'primary': {**TEXT, 'description': 'State the joint effect of the public base case on actual holdings, contributions and shared reserve. Keep the working assumptions with the decision.'},
         'alternatives': {**STRINGS, 'description': 'One personal effect per frozen alternative, in order. Explain why the choice or amount changes or holds. Use plain text, without copying the public case or passing a citation object.'},
         'interactions': {'type': 'array', 'description': 'Link each spot overlay to its actual portfolio inputs. The holdings-based hedge is submitted separately.',
                          'items': obj(
             {'subject': TEXT, 'depends_on': TEXT, 'reason': TEXT}, ['subject', 'depends_on', 'reason'])},
         'spot_discipline': {**OBJECT, 'description': (
                                             'Existing spot {reason,assessments:{name:{assets,decision:HOLD/REDUCE/PREFER_REDUCTION/UNRESOLVED,reason,'
                                             'countercase,alternative,tradeoff,robustness?,reconsider_when,limitations,basis?,source?,quote?,index_proxy?,'
                                             'minimum_net_per_unit_usd?,release?,report_impact?}},reductions?,cases?,withdrawn_impacts?}. '
                                             'Cover each work.spot.assessment_scope.required asset once. Decide per exposure. Omit any joint decision. '
                                             'In row builders, use distinct inputs. '
                                             'countercase gives the strongest objection. tradeoff compares net proceeds, fees, their use, protection and upside forgone. '
                                             'robustness independently tests a favorable exit. Never copy tradeoff or other fields. '
                                             'For HOLD explain the use retained and what would reverse it. For reduction justify the threshold against lost use and redeployment cost. '
                                             'Require robustness for PREFER_REDUCTION, UNIT_VALUE, WALLET_USE, HOLDING_PURPOSE, a HOLD or REDUCE tied to a listed valuation exit_test, '
                                             'and a HOLD challenged by same-size release proceeds. '
                                             'Bind priced judgements to by_valuation using the frozen source and exact assessment quote. HOLDING_PURPOSE tests one by_thesis HOLD. '
                                             'WALLET_USE requires one economic_exits.observation with robustness, no quote or source. '
                                             'UNIT_VALUE requires one by_unit exposure, its own source and quote, conditional HOLD or PREFER_REDUCTION, '
                                             'minimum_net_per_unit_usd and report_impact, no release or quantity. Compare both per-unit values and release costs even with unconfirmed or restricted units. '
                                             'Other non-spot reduction preferences need PREFER_REDUCTION with release={route,quantity,minimum_net_usd}, '
                                             'report_impact and WALLET_USE or direct operating evidence. Exclude conditional sales from reductions and free cash. '
                                             'With missing public prices or a closed session, ACCOUNT_MARK supports only one HOLD per by_account_mark asset, '
                                             'with its source and quote. Use its own mark, units, base and adverse pre-sale-cost changes and compare a favorable exit. '
                                             'Include any exact index_proxy shown and its limits. A private mark cannot justify buying or reducing. '
                                             'OBSERVED_SIZE is only for a size-only HOLD under observed_size, no source or quote. '
                                             'Compare prior_hold_impacts in both comparison_basis views on continued HOLD. Keep or update applicable terms in report_impact. '
                                             'Only for removal give withdrawn_impacts={asset:reason}. This cannot replace report_impact when moving from PREFER_REDUCTION to HOLD. '
                                             'Show material limits by the action. Only a genuine ranking conflict supports UNRESOLVED. '
                                             'Identify the affected scope and give exception with if_clear. Distinguish conflict.ground for RIGHTS (TITLE, SEGREGATION, RETURN) '
                                             'or PRINCIPAL (OBLIGOR, SOLVENCY, PERFORMANCE) from execution limits. Test normal settlement and the loss that flips the choice. '
                                             'The service can derive unresolved report_impact from conflict and reversal. '
                                             'REDUCE needs instrument quantity and cases[asset]={source,quote,tradeoff,currency,book,minimum_net}. '
                                             'Use personal.spot_sale for that book and quantity first. Give positive minimum_net after fees in the quote currency. '
                                             'Never infer future risk or action from cost alone.')},
         'member_reviews': {'type': 'object',
                            'description': 'For a newly assessed monthly member, compare the actual dated amount. '
                             'CONTINUE or REPRICE with the same holding risk and amount can apply individual '
                             'monthly_rechecks from trading.personal. Verify applied_public_reviews on that member. '
                             'Handle any remaining due conditions separately. review_basis is only for an exact '
                             'reuse. A fresh or repriced member already binds its inputs. public_review_basis '
                             'still belongs to the applicable public change. A different decisive product in '
                             'topup.groups[].recovery.basis is a revised or unresolved judgement, not REPRICE.',
                            'additionalProperties': obj({
             'relation': {'type': 'string', 'enum': ['CONTINUE', 'REPRICE', 'REVISE', 'NEW', 'UNRESOLVED',
                                                    'READY', 'ADDITIONAL']},
             'reason': TEXT, 'review_basis': TEXT, 'public_review_basis': TEXT},
             ['relation', 'reason'])},
         'compensation': {'type': 'object', 'additionalProperties': obj({'primary': TEXT, 'alternatives': STRINGS},
                            ['primary', 'alternatives'])},
         'decisions': {'type': 'array', 'items': ALLOCATION_PROPOSAL},
         'reuse': {**OBJECT, 'description': 'Service mapping of explicitly reviewed subjects to exact records. '
                   'In h.portfolio supply a list of confirmed subjects or omit for full reassessment.'}},
        ['expected_version', 'market', 'conclusion', 'choice', 'primary', 'alternatives', 'interactions', 'compensation', 'decisions', 'reuse', 'spot_discipline'],
    ),
    'review': ({'target': OBJECT, 'condition_id': TEXT,
                'outcome': {'type': 'string', 'enum': [*CONDITION_OUTCOMES, 'MEASURED'],
                            'description': 'Use NOT_TRIGGERED for a trigger that did not occur, PARTIAL for mixed '
                                           'evidence, UNKNOWN for insufficient evidence (KEEP only). MEASURED is a '
                                           'separate personal benchmark_comparison and does not settle the condition.'},
                'explanation': TEXT, 'evidence': OBJECTS,
                'also_due': {**OBJECTS, 'description': 'Optional exact monthly targets from the same check’s also_due. '
                             'Only for one later observation with an identical KEEP assessment. Each origin retains '
                             'its own review. For an open assessment supply a common next_review_at.'},
                'impact': {'type': 'string', 'enum': ['KEEP', 'REVISE'],
                           'description': 'KEEP records an observation or confirmation. REVISE changes an investment claim on the target.'},
                'judgement_change': obj({'source': TEXT, 'after': TEXT}, ['source', 'after']),
                'next_review_at': TIME, 'notification': OBJECT,
                'benchmark_comparison': {**OBJECT, 'description': 'Monthly benchmark or kind TOPUP, HEDGE or SPOT. '
                     'Use outcome=MEASURED for returns alone. Use clock=DELIVERED with report_id or DECISION, '
                     'start_at, end_at, basis and later evidence. Preserve the original assessment horizon. '
                     'For HEDGE return all book_quote evidence. The service derives spot_change from paired BTCUSDT trades. '
                     'For SPOT use the portfolio target, condition_id, asset and currency from performance. '
                     'For a full MONTHLY, TOPUP or portfolio SPOT window, sampling=FUND_SESSION uses each '
                     'price_paths asset’s fund_history source. SPOT_TRADES uses trades {entry,exit}, distribution '
                     'and distribution_basis per asset. Use original eligible_ms through due_ms as UTC times and '
                     'state costs separately. These are PRICE_PROXY only. TOPUP later.trigger_review must bind '
                     'the dated original condition. For an unfilled second tranche give first_pct and first_exit_cost. '
                     'Use alternative_exit_cost to compare different sizes. See decision-design.'}},
               ['target', 'condition_id', 'outcome', 'explanation', 'evidence']),
    'research': ({'scope': SCOPE, 'subject': TEXT, 'question': TEXT, 'evidence': OBJECTS,
                  'assets': {**STRINGS, 'description': 'Exact affected PUBLIC product codes for an alias or multiple products. Keep the same assets on completion.'},
                  'window': obj({k: TEXT for k in ('review_at','observation_end','close_at','valid_until','impact')},
                                ['review_at','observation_end','close_at','valid_until','impact']),
                  'expected_version': BUSINESS_VERSION, 'outcome': OBJECT},
                 ['scope', 'subject', 'question', 'evidence', 'expected_version', 'window']),
    'report': ({'purpose': TEXT, 'event_ref': TEXT,
                'update_assessment_ref': {**TEXT, 'pattern': '^[a-f0-9]{64}$',
                    'description': 'Only for reusing the assessed UPDATE reason with all its due notices. '
                                   'Use the reference from the same writing view and keep it through freeze.'},
                'change': {**OBJECT, 'description': 'For UPDATE without a matching obligation, bind event_ref to the '
                           'adopted decision digest. Give base_report_id, path, before from the actual display, '
                           'after from that decision and impact. See feedback writing view change_options. Public '
                           'items use the market (CYCLE, RISK, VALUE). Only allocation.spot uses the joint portfolio '
                           '(PLAN, RISK). Other allocation items use their own member or hedge (PLAN, RISK, VALUE).'},
                'base_report_id': {'type': ['string', 'null'], 'description': 'The structured baseline from trading.feedback, or null on first use.'},
                'assessed_at': TIME, 'public_copy_id': TEXT,
                'changes': {'type': 'object', 'description': 'Regular reports edit allocation only. For existing-position '
                            'supply its adopted decision reference, previous_report_id (null before first display), '
                            'reason and optional comparison. Omit comparison for the same displayed REDUCE or INCREASE '
                            'decision. Explain a new decision with the same direction against the last confirmed display. '
                            'Public items are frozen by trading.market public_copy. Limited reports submit '
                            'only their public risk note. For late tabular facts use risks.conditions={review_ref,quote} '
                            'with a complete passage from the same run public review citing event_ref.'},
                'presentation': obj({'lead': LEAD_EXCERPT,
                                     'additional_lead': {'type': 'array', 'items': LEAD_EXCERPT, 'maxItems': 2}}, ['lead']),
                'pending_review': STRINGS,
                'reviewed_unchanged': STRINGS,
                'market_sources': OBJECT,
                'public_seed': obj({'market': OBJECT, 'sections': OBJECT, 'reviewed_unchanged': STRINGS}, ['market', 'sections']),
                'complete': {'type': 'boolean', 'description': 'Delivery as a complete daily report. '
                             'Use false for an intraday update after daily feedback is confirmed. '
                             'Regular updates still include all six modules and applicable decisions.'},
                'valid_until': TIME, 'decisions': OBJECTS, 'reason': {'type': 'string', 'minLength': 1, 'description': 'For an UPDATE led by an adopted feedback reason, use that exact reason. Review any material omission in the assessment before freezing. For a correction of a delivered report, '
                    'this reader-facing explanation appears first. Identify the former error and current arrangement.'},
                'obligation_ids': STRINGS,
                'supersedes': OBJECT, 'legacy_coverage': OBJECT,
                'decision_coverage': {**OBJECT, 'description': 'Key by original obligation ID. For a successor '
                    'hedge use {excerpt: position_line} from this exact trading.preview_report response, '
                    'including the explanation even when the lead and allocation split the text.'}},
               ['purpose', 'base_report_id', 'assessed_at', 'changes', 'decisions', 'reason']),
    'receiver': ({'report_id': TEXT, 'attempt_id': TEXT, 'expected_destination': OBJECT,
                  'proof': OBJECT, 'creation_marker': TEXT},
                 ['report_id', 'attempt_id', 'expected_destination']),
    'begin_delivery': ({'report_id': TEXT, 'anchor_ref': TEXT, 'expected_destination': OBJECT, 'order': OBJECT},
                       ['report_id', 'anchor_ref', 'expected_destination']),
    'record_delivery': ({'report_id': TEXT, 'action': TEXT, 'receipt': {**OBJECT, 'description':
                         'ACKNOWLEDGE requires schema=BTC_TRANSPORT_RECEIPT_V1, attempt_id, recorded_at, status, '
                         'record_refs and detail. For ACCEPTED use the original {threadId} matching the target. '
                         'For other responses use nonempty original text. Acceptance does not confirm delivery. '
                         'For CONFIRM and CONFIRM_ARCHIVED use the original assistant.tool_calls list, [] if '
                         'verified empty. A count is not a valid readback. Recheck the same turn without resending. '
                         'For a verified NOT_DISPATCHED attempt with the exact native error conversation_too_large, '
                         'record BLOCKED with dispatch_evidence.code=conversation_too_large.'}},
                        ['report_id', 'action', 'receipt']),
}
TRADING_FIELDS['preview_report'] = TRADING_FIELDS['report']
TRADING_FIELDS['personal'][0]['comparisons'] = {
    'type': 'array', 'minItems': 1, 'maxItems': 16,
    'description': 'Read independent alternatives in order against one frozen market and account. '
                   'One monthly_comparison or topup_comparison per item. Returns result or gap per item.',
    'items': obj({k: TRADING_FIELDS['personal'][0][k] for k in ('monthly_comparison', 'topup_comparison')})}
PARAMETERS.update({'trading.' + action: obj({'run_ref': TEXT, **fields}, ['run_ref', *required])
                   for action, (fields, required) in TRADING_FIELDS.items()})
# Internal response metadata from the host collector. The model-facing
# evidence contract accepts only original source content.
PARAMETERS['trading.evidence']['properties']['_issuer_http'] = obj(
    {'status': {'type': 'integer'}, 'last_modified': TEXT, 'digest': TEXT}, ['status', 'last_modified'])
PARAMETERS['trading.web_sync_status'] = obj({'match_main': TEXT, 'portfolio_reads': {'type': 'boolean'}}, [])
PARAMETERS['trading.import_web_accounts'] = obj({'receipt': TEXT}, ['receipt'])
PARAMETERS['trading.import_portfolio_accounts'] = obj({'receipt': TEXT}, ['receipt'])
PARAMETERS['trading.import_local_futures'] = obj({'receipt': TEXT, 'run_ref': TEXT,
                                                'mode': {'type': 'string', 'enum': ['ON_DEMAND']}}, ['receipt'])


def validate_object_read(method, params):
    """Enforce the advertised read shapes before phase checks or Python calls."""
    if (not method.startswith('trading.')
            and method not in {'object.get', 'object.list', 'object.history', 'conditions.due', 'context.personal'}):
        return

    def check(value, schema, path):
        expected = schema['type']
        types = expected if isinstance(expected, list) else [expected]
        matches = {'object': isinstance(value, dict), 'string': isinstance(value, str),
                   'integer': type(value) is int, 'boolean': type(value) is bool,
                   'null': value is None, 'array': isinstance(value, list)}
        if not any(matches[t] for t in types):
            raise ValueError(path + ': expected ' + ' or '.join(types))
        if 'enum' in schema and value not in schema['enum']:
            raise ValueError(path + ': expected ' + ' or '.join(schema['enum']))
        if isinstance(value, str) and len(value) < schema.get('minLength', 0):
            raise ValueError(path + ': expected non-empty string')
        if type(value) is int:
            if ('minimum' in schema and value < schema['minimum']) or ('maximum' in schema and value > schema['maximum']):
                raise ValueError(path + ': integer outside allowed bounds')
        if isinstance(value, list) and 'items' in schema:
            for index, item in enumerate(value):
                check(item, schema['items'], path + '[' + str(index) + ']')
        if isinstance(value, dict) and 'properties' in schema:
            properties = schema['properties']
            for name in schema['required']:
                if name not in value:
                    raise ValueError(path + '.' + name + ': required ' + str(properties[name]['type']))
            for name, field in value.items():
                if name not in properties:
                    raise ValueError(path + '.' + name + ': unsupported field; allowed: ' + ', '.join(properties))
                check(field, properties[name], path + '.' + name)

    check(params, PARAMETERS[method], method + '.params')
