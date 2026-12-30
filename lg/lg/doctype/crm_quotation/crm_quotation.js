// Copyright (c) 2024, extension and contributors
// For license information, please see license.txt
let auto_price_rate = false;

// Only Pay Terms matching the Payment Frequency (billing_terms: Advance/Post) can be picked
function set_payment_term_query(frm) {
    frm.set_query("payment_term", () => {
        if (frm.doc.billing_terms) {
            return { filters: { payment_frequency: frm.doc.billing_terms } };
        }
        return {};
    });
}

async function clear_mismatched_payment_term(frm) {
    if (!frm.doc.billing_terms || !frm.doc.payment_term) return;
    const { message } = await frappe.db.get_value("Pay Term", frm.doc.payment_term, "payment_frequency");
    if (message && message.payment_frequency !== frm.doc.billing_terms) {
        await frm.set_value("payment_term", "");
    }
}

frappe.ui.form.on("CRM Quotation", {
    refresh(frm) {

        set_default_print_format(frm);
        set_payment_term_query(frm);
        frm.set_df_property("total_hp", "read_only", 1);
        if (frm.doc.total_hp && frm.doc.industry) {
            show_filtered_zone_rates(frm);
        }

        frm.add_custom_button(__('Send Email'), function () {
            // Open the same Email dialog
            new frappe.views.CommunicationComposer({
                doc: frm.doc,
                frm: frm,
                subject: __("Quotation: {0}", [frm.doc.name]),
                recipients: frm.doc.contact_email || "",   // customer email field
                sender: "payal@extensioncrm.com",
                attach_document_print: true,  // attach PDF
                message: __("Please find attached quotation."),
            });
        });

        // Add custom button only if document is submitted
        if (frm.doc.docstatus === 1) {
            frm.add_custom_button(__('Create Sub Contract'), function () {
                frappe.model.open_mapped_doc({
                    method: "crm.fcrm.doctype.crm_quotation.crm_quotation.make_crm_contract",
                    frm: frm
                });
            });
        }

        // Add the attachment functionality
        if (frm.doc.__islocal) return;
        render_attachments(frm);

    },
    // Workflow validation
    before_workflow_action(frm, workflow_action) {
        // "Send Quote to Customer" only moves the workflow once the email is sent:
        // open the email dialog instead and apply the action from its success callback
        if (frm.selected_workflow_action === SEND_QUOTE_ACTION) {
            frappe.dom.unfreeze();
            open_quotation_email_dialog(frm);
            // never resolves, so Frappe does not apply the action now
            return new Promise(() => {});
        }

        if (frm.doc.workflow_state === "PO Pending") {

            let uploaded = frm.doc.uploaded;
            if (!uploaded) {
                setTimeout(() => {
                    frappe.dom.unfreeze();
                }, 2000)
                frappe.throw(__('Please upload at least one PDF attachment before proceeding.'));
            }
        }

        // Map each workflow state to its remarks field and display name
        const remarksMapping = {
            "Approval Pending": {
                field: "remarks",
                label: "Approval"
            },
            "Yellow Zone Approval Pending": {
                field: "yellow_zone_approve_rejection_remarks",
                label: "Yellow Zone"
            },
            "Orange Zone Approval Pending": {
                field: "orange_zone_approve_rejection_remarks",
                label: "Orange Zone"
            },
            "Red Zone Approval Pending": {
                field: "red_zone_approve_rejection_remarks",
                label: "Red Zone"
            }
        };

        let current = remarksMapping[frm.doc.workflow_state];
        if (current && !frm.doc[current.field]) {
            setTimeout(() => {
                frappe.dom.unfreeze();
            }, 1000);
            frappe.throw(__("Please enter remarks for {0} before proceeding.", [current.label]));
        }
    },


    start_date: function (frm) {
        generate_billing_schedule(frm)
        calculate_amc_duration(frm);

    },
    end_date: function (frm) {
        generate_billing_schedule(frm)
        calculate_amc_duration(frm);

    },
    payment_term: function (frm) {
        generate_billing_schedule(frm)
        calculate_amc_duration(frm);

    },

    payment_frequency: function (frm) {
        generate_billing_schedule(frm)
    },
    industry(frm) {
        if (frm.doc.total_hp) {
            show_filtered_zone_rates(frm);
        }
    },
    billing_terms: async function (frm) {
        await clear_mismatched_payment_term(frm);
        generate_billing_schedule(frm)
    },

    date(frm) {
        update_valid_till(frm);
    },

    zone(frm) {
        fetch_price_rate_from_zone(frm);
    },
    price_rate: function (frm) {
        calculate_amount(frm)
        fetch_zone_from_price_rate(frm);

    },
    total_hp: function (frm) {
        calculate_amount(frm)
    },
    total_tonne: function (frm) {
        calculate_total_ton_amount(frm)
    },
    price_rate_as_per_ton: function (frm) {
        calculate_total_ton_amount(frm)
    },
    amc_year: function (frm) {
        calculate_amount(frm)
        detect_multi_year(frm)
    },
    amc_term: function (frm) {
        detect_multi_year(frm)
    },
    start_date_as_per_po: function (frm) {
        generate_billing_schedule_as_per_po_date(frm)
    },
    end_date_as_per_po: function (frm) {
        generate_billing_schedule_as_per_po_date(frm)
    },
    price_rate__as_per_year: function (frm) {
        calculate_amount(frm)
        generate_billing_schedule(frm)
    }


});


const SEND_QUOTE_ACTION = "Send Quote to Customer";

// Standard email dialog prefilled with the customer's email, a covering note and
// the quotation PDF. The workflow moves to Customer Approval Pending only after the
// email is sent; closing the dialog leaves the quotation as it is.
function open_quotation_email_dialog(frm) {
    frappe.call({
        method: "lg.lg.doctype.crm_quotation.crm_quotation.get_quotation_email_defaults",
        args: { docname: frm.doc.name },
    }).then((r) => {
        const defaults = r.message || {};
        const composer = new frappe.views.CommunicationComposer({
            doc: frm.doc,
            frm: frm,
            recipients: defaults.recipients || "",
            subject: defaults.subject,
            message: defaults.message,
            attach_document_print: true,
            success: () => apply_send_quote_action(frm),
        });

        // attach the quotation's own print format, not just the first one listed
        if (defaults.print_format) {
            composer.dialog.fields_dict.select_print_format.$input.val(defaults.print_format);
        }

        if (!defaults.recipients) {
            frappe.show_alert({
                message: __("No customer email found on the quotation or the customer"),
                indicator: "orange",
            });
        }
    });
}


function apply_send_quote_action(frm) {
    frappe.xcall("frappe.model.workflow.apply_workflow", {
        doc: frm.doc,
        action: SEND_QUOTE_ACTION,
    }).then((doc) => {
        frappe.model.sync(doc);
        // the composer reloads the doc after sending; reload again so the form
        // shows the new workflow state, not the one fetched before it changed
        frm.reload_doc();
    }).catch(() => {
        // retrying the action would open the dialog and email the customer again
        frappe.msgprint(
            __("The email was sent, but the quotation could not be moved to Customer Approval Pending. Please ask your administrator to update the workflow state.")
        );
    });
}


// ============================================================================
// Year-wise pricing
//
// price_rate__as_per_year is a comma separated list of the TOTAL charge for each
// year from year 2 onward: the first value is year 2, the second year 3, and so
// on. It is an amount, not a per-HP rate. Year 1 is always total_hp * price_rate.
// Keep in sync with get_amount_for_year() in crm_quotation.py.
// ============================================================================

function get_yearly_amounts(frm) {
    return String(frm.doc.price_rate__as_per_year || "")
        .split(",")
        .map(v => parseFloat(String(v).trim()))
        .filter(v => !isNaN(v) && v > 0);
}

function get_contract_months(frm) {
    return cint(frm.doc.amc_term) || (cint(frm.doc.amc_year) * 12);
}

// Charge for one contract year (1-based), prorated when that year is partial.
function get_annual_amount(frm, year_no) {
    const total_months = get_contract_months(frm);
    const months = Math.max(0, Math.min(12, total_months - (year_no - 1) * 12));

    let annual;
    if (year_no <= 1) {
        annual = flt(frm.doc.total_hp) * flt(frm.doc.price_rate);
    } else {
        const amounts = get_yearly_amounts(frm);
        annual = amounts.length
            // when fewer values than years are given, carry the last one forward
            ? flt(amounts[Math.min(year_no - 2, amounts.length - 1)])
            : flt(frm.doc.total_hp) * flt(frm.doc.price_rate);
    }

    return annual * (months / 12);
}

function get_installment_amounts(frm, dates, start_date) {
    const startObj = frappe.datetime.str_to_obj(start_date);
    const advance = (frm.doc.billing_terms || "Post") === "Advance";

    const year_of = dates.map(d => {
        const elapsed =
            (d.getFullYear() - startObj.getFullYear()) * 12 +
            (d.getMonth() - startObj.getMonth());
        // an Advance installment is dated at the start of the period it covers,
        // a Post one at the end - so the end date of year 1 still belongs to year 1
        const anchor = advance ? elapsed : Math.max(0, elapsed - 1);
        return Math.floor(anchor / 12) + 1;
    });

    const per_year = {};
    year_of.forEach(y => { per_year[y] = (per_year[y] || 0) + 1; });

    return dates.map((d, i) => flt(get_annual_amount(frm, year_of[i]) / per_year[year_of[i]]));
}

function calculate_total_ton_amount(frm) {
    const total_ton = frm.doc.total_tonne
    const priceRate_ton = frm.doc.price_rate_as_per_ton
    const amcYear = frm.doc.amc_year
    let res = total_ton * priceRate_ton * amcYear
    frm.set_value('total_as_ton_inr', res)


}

async function generate_billing_schedule(frm) {
    const {
        start_date,
        end_date,
        payment_frequency,
        payment_term,
        amount: total_amount,
    } = frm.doc;

    const billing_terms = frm.doc.billing_terms || "Post"; // Pre or Post or Advance

    if (!start_date || !end_date || !payment_frequency || !total_amount) {
        return;
    }

    frm.clear_table("billing_schedule");

    // =====================================================
    // 🔹 Special Case: 100% (Partial Contract)
    // =====================================================
    if (payment_frequency === "100% for Partial Contract") {

        let billing_date = (billing_terms === "Advance")
            ? frappe.datetime.str_to_obj(start_date)
            : frappe.datetime.str_to_obj(end_date);

        // 🔹 Get minimum days row from Payment Term
        let min_row = null;
        if (payment_term) {
            await frappe.db.get_doc("Pay Term", payment_term).then(doc => {
                if (doc && doc.payment_term_portions?.length > 0) {
                    min_row = doc.payment_term_portions.reduce((prev, curr) => {
                        return (curr.days || 0) < (prev.days || 0) ? curr : prev;
                    });
                }
            });
        }

        let min_days = min_row ? min_row.days : 0;

        const row = frm.add_child("billing_schedule");
        row.billing_date = frappe.datetime.obj_to_str(billing_date);

        let payment_date_obj = new Date(billing_date.getTime());
        payment_date_obj.setDate(payment_date_obj.getDate() + min_days);
        row.payment_date = frappe.datetime.obj_to_str(payment_date_obj);

        row.amount = flt(total_amount);
        row.billing_term = "Full Payment";
        row.status = "Not Billed";
        row.invoice_portion = 100;

        frm.refresh_field("billing_schedule");
        return;
    }

    // =====================================================
    // 🔹 Normal Frequency Logic
    // =====================================================

    const freq_map = {
        "Monthly": 1,
        "Quarterly": 3,
        "Semi-Annually": 6,
        "Annually": 12
    };

    const months_to_add = freq_map[payment_frequency];
    if (!months_to_add) return;

    let term_counter = 1;
    let end_obj = frappe.datetime.str_to_obj(end_date);
    let dates = [];

    // 🔹 If billing_terms is Advance, start with start_date
    if (billing_terms === "Advance") {
        dates.push(frappe.datetime.str_to_obj(start_date));
    }

    let current = frappe.datetime.str_to_obj(start_date);

    while (true) {
        let next = new Date(current.getTime());
        next.setMonth(next.getMonth() + months_to_add);

        if (next > end_obj) {
            dates.push(end_obj);
            break;
        } else {
            dates.push(next);
            current = next;
        }
    }

    // 🔹 Remove duplicate end date in Advance case
    if (billing_terms === "Advance" && dates.length > 1) {
        dates.pop();
    }


    // 🔹 Get minimum days row from Payment Term
    let min_row = null;
    if (payment_term) {
        await frappe.db.get_doc("Pay Term", payment_term).then(doc => {
            if (doc && doc.payment_term_portions?.length > 0) {
                min_row = doc.payment_term_portions.reduce((prev, curr) => {
                    return (curr.days || 0) < (prev.days || 0) ? curr : prev;
                });
            }
        });
    }

    let min_days = min_row ? min_row.days : 0;
    let min_invoice_portion = min_row ? min_row.invoice_portion : 100;

    const installment_amounts = get_installment_amounts(frm, dates, start_date);

    for (let i = 0; i < dates.length; i++) {
        const row = frm.add_child("billing_schedule");
        row.billing_date = frappe.datetime.obj_to_str(dates[i]);

        let billing_date_obj = new Date(dates[i].getTime());
        billing_date_obj.setDate(billing_date_obj.getDate() + min_days);
        row.payment_date = frappe.datetime.obj_to_str(billing_date_obj);

        row.amount = installment_amounts[i];
        row.billing_term = get_ordinal(term_counter++) + " Term";
        row.status = "Not Billed";
        row.invoice_portion = min_invoice_portion;
    }

    frm.refresh_field("billing_schedule");
}

function get_ordinal(n) {
    const s = ["th", "st", "nd", "rd"], v = n % 100;
    return n + (s[(v - 20) % 10] || s[v] || s[0]);
}


async function generate_billing_schedule_as_per_po_date(frm) {
    console.log("Starting generate_billing_schedule_as_per_po_date...");
    
    const {
        start_date_as_per_po,
        end_date_as_per_po,
        payment_frequency,
        payment_term,
        amount: total_amount,
    } = frm.doc;

    const billing_terms = frm.doc.billing_terms || "Post"; 
    
    console.log("Input Values:", {
        start_date_as_per_po,
        end_date_as_per_po,
        payment_frequency,
        payment_term,
        total_amount,
        billing_terms
    });

    if (!end_date_as_per_po || !start_date_as_per_po || !payment_frequency || !total_amount) {
        console.warn("Missing required fields. Execution stopped.");
        return;
    }

    frm.clear_table("billing_schedule");

    // =====================================================
    // 🔹 Special Case: 100% (Partial Contract)
    // =====================================================
    if (payment_frequency === "100% for Partial Contract") {
        console.log("Logic: 100% for Partial Contract detected.");

        let billing_date = (billing_terms === "Advance")
            ? frappe.datetime.str_to_obj(start_date_as_per_po)
            : frappe.datetime.str_to_obj(end_date_as_per_po);

        let min_days = 0;
        if (payment_term) {
            await frappe.db.get_doc("Pay Term", payment_term).then(doc => {
                if (doc && doc.payment_term_portions?.length > 0) {
                    let min_row = doc.payment_term_portions.reduce((prev, curr) => {
                        return (curr.days || 0) < (prev.days || 0) ? curr : prev;
                    });
                    min_days = min_row ? min_row.days : 0;
                    console.log("Fetched min_days from Pay Term:", min_days);
                }
            });
        }

        const row = frm.add_child("billing_schedule");
        row.billing_date = frappe.datetime.obj_to_str(billing_date);

        let payment_date_obj = new Date(billing_date.getTime());
        payment_date_obj.setDate(payment_date_obj.getDate() + min_days);
        row.payment_date = frappe.datetime.obj_to_str(payment_date_obj);

        row.amount = flt(total_amount);
        row.billing_term = "Full Payment";
        row.status = "Not Billed";
        row.invoice_portion = 100;

        console.log("Row added for 100% Partial Contract:", row);
        frm.refresh_field("billing_schedule");
        return;
    }

    // =====================================================
    // 🔹 Normal Frequency Logic
    // =====================================================
    const freq_map = {
        "Monthly": 1,
        "Quarterly": 3,
        "Semi-Annually": 6,
        "Annually": 12
    };

    const months_to_add = freq_map[payment_frequency];
    console.log("Months to add based on frequency:", months_to_add);
    
    if (!months_to_add) {
        console.error("Invalid frequency mapping.");
        return;
    }

    let term_counter = 1;
    let end_obj = frappe.datetime.str_to_obj(end_date_as_per_po);
    let dates = [];

    if (billing_terms === "Advance") {
        dates.push(frappe.datetime.str_to_obj(start_date_as_per_po));
    }

    let current = frappe.datetime.str_to_obj(start_date_as_per_po);

    while (true) {
        let next = new Date(current.getTime());
        next.setMonth(next.getMonth() + months_to_add);

        if (next > end_obj) {
            dates.push(end_obj);
            break;
        } else {
            dates.push(next);
            current = next;
        }
    }

    if (billing_terms === "Advance" && dates.length > 1) {
        dates.pop();
    }

    console.log("Calculated schedule dates:", dates);

    // Year-wise pricing: each year's charge split across its own installments
    const per_row_amount_list = get_installment_amounts(frm, dates, start_date_as_per_po);

    let min_days = 0;
    let min_invoice_portion = 100;

    if (payment_term) {
        await frappe.db.get_doc("Pay Term", payment_term).then(doc => {
            if (doc && doc.payment_term_portions?.length > 0) {
                let min_row = doc.payment_term_portions.reduce((prev, curr) => {
                    return (curr.days || 0) < (prev.days || 0) ? curr : prev;
                });
                min_days = min_row ? min_row.days : 0;
                min_invoice_portion = min_row ? min_row.invoice_portion : 100;
                console.log("Fetched Pay Term values:", { min_days, min_invoice_portion });
            }
        });
    }

    for (let i = 0; i < dates.length; i++) {
        const row = frm.add_child("billing_schedule");
        row.billing_date = frappe.datetime.obj_to_str(dates[i]);

        let billing_date_obj = new Date(dates[i].getTime());
        billing_date_obj.setDate(billing_date_obj.getDate() + min_days);
        row.payment_date = frappe.datetime.obj_to_str(billing_date_obj);

        row.amount = per_row_amount_list[i];
        row.billing_term = get_ordinal(term_counter++) + " Term";
        row.status = "Not Billed";
        row.invoice_portion = min_invoice_portion;
        
        console.log(`Added row ${i+1}:`, row);
    }

    frm.refresh_field("billing_schedule");
    console.log("Billing schedule generation complete.");
}

function get_ordinal(n) {
    const s = ["th", "st", "nd", "rd"], v = n % 100;
    return n + (s[(v - 20) % 10] || s[v] || s[0]);
}






function fetch_price_rate_from_zone(frm) {
    if (!frm.doc.zone) return;

    // Get HTML inside zone_rates field
    let $wrapper = frm.fields_dict.zone_rates.$wrapper;

    let $rows = $wrapper.find("tbody tr");

    let found = false;
    let rate = 0;

    $rows.each(function (idx) {
        let $cells = $(this).find("td");

        if ($cells.length >= 4) {
            let zone_name = $cells.eq(3).text().trim();   // 4th col = Zone
            if (zone_name === frm.doc.zone) {
                rate = parseFloat($cells.eq(2).text().trim()) || 0;  // 3rd col = Max Rate
                found = true;
                return false; // stop looping once match is found
            }
        }
    });


}





function calculate_amount(frm) {
    const total_months = get_contract_months(frm);

    if (!total_months) {
        // fall back to the old shape when the term is not known yet
        frm.set_value('amount', flt(frm.doc.total_hp) * flt(frm.doc.price_rate) * cint(frm.doc.amc_year));
        return;
    }

    // sum each contract year at its own rate, so a year-2 rate in
    // price_rate__as_per_year is reflected in the total
    let res = 0;
    for (let year = 1; (year - 1) * 12 < total_months; year++) {
        res += get_annual_amount(frm, year);
    }

    frm.set_value('amount', res);
}



frappe.ui.form.on('Product Details', {
    hp(frm, cdt, cdn) {
        calculate_total_total_hp_for_quotation(frm);
        if (frm.doc.industry) {
            show_filtered_zone_rates(frm);
        }
    },
    tonnes(frm, cdt, cdn) {
        calculate_total_ton_hp_for_quotation(frm);
    },
    // tonnes is fetched from model_no, which does not fire the tonnes event
    model_no(frm, cdt, cdn) {
        setTimeout(() => calculate_total_ton_hp_for_quotation(frm), 500);
    },
    product_details_remove(frm) {
        calculate_total_ton_hp_for_quotation(frm);
    }
});

function calculate_total_total_hp_for_quotation(frm) {
    let total = 0;
    (frm.doc.product_details || []).forEach(row => {
        const val = parseFloat(row.hp);
        if (!isNaN(val)) total += val;
    });
    auto_price_rate = true;
    frm.set_value("total_hp", total);

    priceRate(frm);
    if (frm.doc.industry) {
        show_filtered_zone_rates(frm);
    }
}

function calculate_total_ton_hp_for_quotation(frm) {
    let total = 0;
    (frm.doc.product_details || []).forEach(row => {
        const val = parseFloat(row.tonnes);
        if (!isNaN(val)) total += val;
    });
    auto_price_rate = true;
    frm.set_value("total_tonne", total);

}


function update_valid_till(frm) {
    if (frm.doc.date) {
        const valid_till = frappe.datetime.add_days(frm.doc.date, 15);
        frm.set_value('valid_till', valid_till)
    }
}

function priceRate(frm) {
    if (!frm.doc.industry || !frm.doc.total_hp) return;
    if (!auto_price_rate && frm.doc.price_rate) return;

    frappe.call({
        method: "lg.lg.doctype.crm_quotation.crm_quotation.get_zone_from_vertical_master",
        args: {
            horse_power: frm.doc.total_hp,
            project_type: frm.doc.industry,
            start_date: frm.doc.start_date,
            end_date: frm.doc.end_date,
            price_rate: frm.doc.price_rate || null
        },
        callback: function (r) {
            if (r.message) {
                if (r.message.error) return;

                frm.set_value("zone", r.message.zone || "");
                let rate = parseFloat(r.message.price_rate) || 0;
                let min_rate = parseFloat(r.message.minimum_rate || 0);
                let max_rate = parseFloat(r.message.maximum_rate || 0);
                let manual_rate = parseFloat(frm.doc.price_rate || 0);

                if (!frm.doc.price_rate || frm.doc.price_rate == 0) {
                    frm.set_value("price_rate", rate);
                    frm.set_value("amount", rate);
                } else {
                    if (manual_rate >= min_rate && manual_rate <= max_rate) {
                        frm.set_value("amount", manual_rate);
                    } else {
                        frm.set_value("price_rate", rate);
                        frm.set_value("amount", rate);
                    }
                }

                set_amc_values(frm, r.message.amc_year || 0, r.message.amc_term || 0);
                auto_price_rate = false;
            }
        }
    });
}




async function fetch_zone_from_price_rate(frm) {

    if (!frm.doc.industry || !frm.doc.total_hp || !frm.doc.price_rate) return;

    try {

        // Step 1: CRM Industry
        let indRes = await frappe.db.get_list('CRM Industry', {
            filters: { name: frm.doc.industry },
            fields: ['parent_vertical'],
            limit: 1
        });

        if (!indRes.length || !indRes[0].parent_vertical) return;

        let parent_vertical = indRes[0].parent_vertical;

        // Step 2: Vertical Master
        let vmRes = await frappe.db.get_list('Vertical Master', {
            filters: { name: parent_vertical },
            fields: ['name'],
            limit: 1
        });

        if (!vmRes.length) return;

        let doc = await frappe.db.get_doc('Vertical Master', vmRes[0].name);

        let total_hp = parseFloat(frm.doc.total_hp);
        let rate = parseFloat(frm.doc.price_rate);

        let matched_zone = "";

        let rows = doc.hp_and_zone_details || [];

        let lowestRow = null;
        let highestRow = null;
        let lowestRate = Infinity;
        let highestRate = -Infinity;

        for (let row of rows) {

            let range = row.hp?.replace("HP", "").trim();
            if (!range) continue;

            let minVal, maxVal;

            if (range.includes("~")) {
                [minVal, maxVal] = range.split("~").map(p => parseFloat(p.trim()));
            } else {
                minVal = maxVal = parseFloat(range);
            }

            let hpMatched = total_hp >= minVal && total_hp <= maxVal;

            let min_rate = parseFloat(row.minimum_rate) || 0;
            let max_rate = parseFloat(row.maximum_rate) || 0;

            // track lowest & highest rate rows
            if (min_rate < lowestRate) {
                lowestRate = min_rate;
                lowestRow = row;
            }

            if (max_rate > highestRate) {
                highestRate = max_rate;
                highestRow = row;
            }

            if (hpMatched && rate >= min_rate && rate <= max_rate) {
                matched_zone = row.zone;
            }
        }

        // fallback logic
        if (!matched_zone) {

            if (rate > highestRate && highestRow) {
                matched_zone = highestRow.zone;   // Green assumed
            }

            else if (rate < lowestRate && lowestRow) {
                matched_zone = lowestRow.zone;   // Red assumed
            }
        }

        frm.set_value("zone", matched_zone || "");

    } catch (error) {
        console.error("Zone Fetch Error:", error);
        frappe.msgprint("Error while calculating zone.");
    }
}


function show_filtered_zone_rates(frm) {
    if (!frm.doc.industry || !frm.doc.total_hp) return;

    // Step 1: Get CRM Industry record
    frappe.db.get_list('CRM Industry', {
        filters: { name: frm.doc.industry },
        fields: ['parent_vertical'],
        limit: 1
    }).then(indRes => {
        if (!indRes.length || !indRes[0].parent_vertical) return;

        let parent_vertical = indRes[0].parent_vertical;

        // Step 2: Get Vertical Master record using parent_vertical
        frappe.db.get_list('Vertical Master', {
            filters: { name1: parent_vertical },
            fields: ['name'],
            limit: 1
        }).then(vmRes => {
            if (!vmRes.length) return;

            // Step 3: Fetch full Vertical Master doc
            frappe.db.get_doc('Vertical Master', vmRes[0].name).then(doc => {
                let entered_total_hp = parseFloat(frm.doc.total_hp);
                let html = `<table class="table table-bordered" style="margin-top:10px;">
                    <thead>
                        <tr>
                            <th>HP</th>
                            <th>Minimum Rate</th>
                            <th>Maximum Rate</th>
                            <th>Zone</th>
                        </tr>
                    </thead>
                    <tbody>`;

                let matched = false;

                (doc.hp_and_zone_details || []).forEach(row => {
                    let range = row.hp?.replace("HP", "").trim();
                    let min_rate = row.minimum_rate ?? "";
                    let max_rate = row.maximum_rate ?? "";
                    let zone = row.zone || "";

                    let match = false;
                    try {
                        if (range.includes("~")) {
                            const [min, max] = range.split("~").map(p => parseFloat(p.trim()));
                            if (entered_total_hp >= min && entered_total_hp <= max) match = true;
                        } else {
                            const total_hp_val = parseFloat(range);
                            if (entered_total_hp === total_hp_val) match = true;
                        }
                    } catch (e) { }

                    if (match) {
                        matched = true;
                        html += `<tr>
                            <td>${row.hp}</td>
                            <td>${min_rate}</td>
                            <td>${max_rate}</td>
                            <td>${zone}</td>
                        </tr>`;
                    }
                });

                if (!matched) {
                    html += `<tr><td colspan="4" style="text-align:center;">No matching zone rates found</td></tr>`;
                }

                html += `</tbody></table>`;

                // Step 4: Set table in field
                frm.set_df_property("zone_rates", "options", html);
                fetch_price_rate_from_zone(frm)
                frm.refresh_field("zone_rates");
            });
        });
    });
}


function calculate_amc_duration(frm) {
    if (!frm.doc.start_date || !frm.doc.end_date) {
        set_amc_values(frm, 0, 0);
        return;
    }

    const start = frappe.datetime.str_to_obj(frm.doc.start_date);
    const end = frappe.datetime.str_to_obj(frm.doc.end_date);

    if (start > end) {
        frappe.msgprint(__('End Date must be after Start Date'));
        set_amc_values(frm, 0, 0);
        return;
    }

    const total_months = get_amc_months(start, end);
    set_amc_values(frm, Math.floor(total_months / 12), total_months);
}

// Inclusive month count, e.g. 01-Jan-25 -> 31-Dec-26 = 24, 15-Jan-25 -> 14-Feb-25 = 1.
// Mirrors get_amc_months() in crm_quotation.py - keep both in sync.
function get_amc_months(start, end) {
    // the end date is inclusive, so measure up to the day after it
    const till = new Date(end.getFullYear(), end.getMonth(), end.getDate() + 1);

    let months = (till.getFullYear() - start.getFullYear()) * 12 + (till.getMonth() - start.getMonth());

    // anchor = start date shifted by that many whole months
    const anchor = new Date(start.getFullYear(), start.getMonth() + months, start.getDate());
    if (anchor > till) {
        months -= 1;
    }

    // any leftover days count as a further (part) month
    const anchored = new Date(start.getFullYear(), start.getMonth() + months, start.getDate());
    if (anchored < till) {
        months += 1;
    }

    return Math.max(months, 0);
}

function set_amc_values(frm, years, months) {
    frm.set_df_property("amc_year", "read_only", 0);
    frm.set_df_property("amc_term", "read_only", 0);

    frm.set_value("amc_year", years);
    frm.set_value("amc_term", months);

    frm.set_df_property("amc_year", "read_only", 1);
    frm.set_df_property("amc_term", "read_only", 1);

    detect_multi_year(frm);
}

// Auto detect a multi year quotation purely from amc_year / amc_term.
function detect_multi_year(frm) {
    const is_multi_year = (cint(frm.doc.amc_term) > 12 || cint(frm.doc.amc_year) > 1) ? 1 : 0;

    if (cint(frm.doc.is_multi_year) !== is_multi_year) {
        frm.set_value("is_multi_year", is_multi_year);
    }

    set_default_print_format(frm);
}

// Multi year quotations default to the year-wise print format.
function set_default_print_format(frm) {
    const print_format = cint(frm.doc.is_multi_year)
        ? "AMC Offer Quote Multi Year"
        : "AMC Offer quote";

    // frm.meta IS locals.DocType["CRM Quotation"] (form.js: this.meta =
    // frappe.get_doc("DocType", this.doctype)) - the very object the DocType editor
    // binds to and saves. A plain assignment leaks into that save and trips
    // "Standard DocType cannot have default print format, use Customize Form".
    //
    // Defining it non-enumerable keeps it readable by frappe.meta.get_print_formats()
    // and the print view, while JSON.stringify - which is how the doc is sent to the
    // server - skips it entirely.
    try {
        Object.defineProperty(frm.meta, "default_print_format", {
            value: print_format,
            enumerable: false,
            writable: true,
            configurable: true,
        });
    } catch (e) {
        // a print-format preference must never stop the form from rendering
    }
}


frappe.ui.form.on("Contract Billing Schedule", {
    billed_date: function (frm, cdt, cdn) {
        console.log('workign')
        calculate_payment_due_date(frm, cdt, cdn);
    }
});

function calculate_payment_due_date(frm, cdt, cdn) {
    console.log('insi de workign')
    var row = locals[cdt][cdn]
    if (!frm.doc.payment_term) {
        return;
    }

    frappe.db.get_doc("Pay Term", frm.doc.payment_term).then(term_doc => {
        if (term_doc && term_doc.payment_term_portions && term_doc.payment_term_portions.length > 0) {
            // 🔹 Get row with minimum days
            let min_row = term_doc.payment_term_portions.reduce((prev, curr) => {
                return (curr.days || 0) < (prev.days || 0) ? curr : prev;
            });

            let min_days = min_row.days || 0;

            // 🔹 Add min_days to billed_date
            let billed_date_obj = frappe.datetime.str_to_obj(row.billed_date);
            billed_date_obj.setDate(billed_date_obj.getDate() + min_days);
            let payment_date = frappe.datetime.obj_to_str(billed_date_obj);
            console.log("payment date", payment_date)
            console.log("👉 billed_date:", row.billed_date);
            console.log("👉 min_days:", min_days);
            console.log("👉 calculated payment_date:", payment_date);
            // 🔹 Update field
            frappe.model.set_value(cdt, cdn, "payment_date", payment_date);
        }
    });
}


// ============================================================================
// Attachments tab: upload PDFs and preview them below the button.
//
// Every lookup is scoped to this form's own wrapper. Frappe keeps previously
// opened quotations in the DOM (hidden), so page-wide ids like #pdf-preview
// would render the preview into another, hidden form.
// ============================================================================

function render_attachments(frm) {
    const $wrapper = $(frm.fields_dict.attachments.wrapper).empty();

    $wrapper.append(`
        <div>
            <button class="btn btn-sm btn-primary upload-pdf-btn">${__("Upload PDF")}</button>
            <div class="pdf-tabs mt-3 nav nav-tabs"></div>
            <div class="pdf-preview mt-3"></div>
        </div>
    `);

    const $tabs = $wrapper.find(".pdf-tabs");
    const $preview = $wrapper.find(".pdf-preview");

    const render_preview = (file_url) => {
        const url = encodeURI(file_url);
        $preview.html(`
            <p><a href="${url}" target="_blank" class="link-primary">${__("Open In New Tab")}</a></p>
            <iframe src="${url}" style="width: 100%; height: 600px; border: 1px solid #ccc;"></iframe>
        `);
    };

    const render_tabs = (files) => {
        $tabs.empty();
        $preview.empty();

        const can_delete = frm.attachments && frm.attachments.can_delete_attachment();

        files.forEach((file, index) => {
            const $tab = $(`<a class="nav-link ${index === 0 ? "active" : ""}" href="#"></a>`)
                .attr("data-url", file.file_url)
                .append($("<span>").text(file.file_name))
                .appendTo($tabs);

            if (can_delete) {
                $(`<span class="remove-pdf ml-2 text-muted" title="${__("Remove")}">&times;</span>`)
                    .css({ cursor: "pointer", "font-size": "16px", "line-height": 1 })
                    .on("click", (e) => {
                        e.preventDefault();
                        e.stopPropagation();
                        remove_file(file);
                    })
                    .appendTo($tab);
            }
        });

        if (files.length) {
            render_preview(files[0].file_url);
        } else {
            $preview.html(`<p class="text-muted">${__("No PDF uploaded yet.")}</p>`);
        }

        $tabs.find("a").on("click", function (e) {
            e.preventDefault();
            $tabs.find("a").removeClass("active");
            $(this).addClass("active");
            render_preview($(this).attr("data-url"));
        });
    };

    const fetch_and_render_files = () => {
        frappe.call({
            method: "frappe.client.get_list",
            args: {
                doctype: "File",
                filters: {
                    attached_to_doctype: frm.doctype,
                    attached_to_name: frm.doc.name,
                    is_folder: 0,
                    file_url: ["like", "%.pdf"],
                },
                fields: ["name", "file_url", "file_name"],
                order_by: "creation desc",
                limit_page_length: 100,
            },
            callback: (r) => render_tabs(r.message || []),
        });
    };

    const remove_file = (file) => {
        frappe.confirm(
            __("Remove {0} from this quotation?", [frappe.utils.escape_html(file.file_name)]),
            () => {
                // also refreshes the attachment list in the form sidebar
                frm.attachments.remove_attachment(file.name, () => {
                    fetch_and_render_files();
                    unmark_uploaded_if_empty();
                });
            }
        );
    };

    // With every PDF removed, "PO Pending" must ask for an upload again
    const unmark_uploaded_if_empty = () => {
        if (!frm.doc.uploaded || frm.doc.docstatus !== 0) return;
        frappe.db.count("File", {
            filters: {
                attached_to_doctype: frm.doctype,
                attached_to_name: frm.doc.name,
                is_folder: 0,
                file_url: ["like", "%.pdf"],
            },
        }).then((count) => {
            if (!count) {
                frm.set_value("uploaded", 0);
                frm.save();
            }
        });
    };

    // Mark the quotation as having a PDF (checked before "PO Pending" can move on).
    // Saved once: on_success fires per file, and parallel saves of the same
    // document fail with "Document has been modified".
    const mark_uploaded = () => {
        if (frm.doc.uploaded || frm.doc.docstatus !== 0 || frm._saving_uploaded) return;
        frm._saving_uploaded = true;
        frm.set_value("uploaded", 1);
        frm.save().finally(() => { frm._saving_uploaded = false; });
    };

    $wrapper.find(".upload-pdf-btn").on("click", () => {
        new frappe.ui.FileUploader({
            allow_multiple: true,
            doctype: frm.doctype,
            docname: frm.doc.name,
            restrictions: { allowed_file_types: [".pdf"] },
            on_success: () => {
                fetch_and_render_files();
                mark_uploaded();
            },
        });
    });

    fetch_and_render_files();
}
