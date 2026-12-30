/**
 * UDAAN HUB Google Forms bridge.
 *
 * Install one copy of this script per slab response spreadsheet (OG Gang, Slab 1, Slab 2, Couple):
 * Google Sheet > Extensions > Apps Script.
 *
 * Set ACCESS_TOKEN to a long random secret. Use the same value in UDAAN HUB > Google Sync.
 * Deploy as a Web App, execute as you, and allow access to anyone with the URL.
 * The token is checked on every request. Keep the URL and token private.
 */

const ACCESS_TOKEN = "REPLACE_WITH_A_LONG_RANDOM_SECRET";
const RESPONSE_SHEET_NAME = ""; // Leave blank to use the first sheet, or enter e.g. "Form Responses 1".
// Optional: paste https://YOUR-RENDER-URL/api/google-webhook and add an "On form submit" trigger for instant (<1s) sync.
const HUB_WEBHOOK_URL = "";


/**
 * Optional Apps Script installable trigger: Triggers > Add Trigger > onFormSubmit > From spreadsheet > On form submit.
 * Instantly notifies UDAAN HUB when a new Google Form response arrives.
 */
function onFormSubmit() {
  if (!HUB_WEBHOOK_URL) return;
  try {
    UrlFetchApp.fetch(HUB_WEBHOOK_URL, {
      method: "post",
      contentType: "application/json",
      payload: JSON.stringify({token: ACCESS_TOKEN}),
      muteHttpExceptions: true
    });
  } catch (err) {
    Logger.log("Webhook notify warning: " + err);
  }
}


/**
 * Run this function manually once from the Apps Script editor.
 * It prompts the sheet owner to authorize reading the response sheet
 * and sending confirmation emails through MailApp.
 */
function authorizeServices() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const quota = MailApp.getRemainingDailyQuota();
  const storage = DriveApp.getStorageLimit();
  Logger.log("Authorized spreadsheet: " + ss.getName());
  Logger.log("Available email recipients today: " + quota);
  Logger.log("Drive authorized (storage limit bytes): " + storage);
}

function doGet(e) {
  if (!e || !e.parameter || e.parameter.token !== ACCESS_TOKEN) {
    return json_({ok: false, error: "Unauthorized"});
  }
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const sheet = RESPONSE_SHEET_NAME
      ? ss.getSheetByName(RESPONSE_SHEET_NAME)
      : ss.getSheets()[0];
    if (!sheet) return json_({ok: false, error: "Response sheet not found"});
    const values = sheet.getDataRange().getDisplayValues();
    if (values.length < 2) return json_({ok: true, headers: values[0] || [], rows: []});
    const headers = values[0];
    const rows = [];
    for (let i = 1; i < values.length; i++) {
      if (values[i].every(v => !String(v).trim())) continue;
      rows.push({rowNumber: i + 1, values: values[i]});
    }
    return json_({ok: true, headers: headers, rows: rows});
  } catch (err) {
    return json_({ok: false, error: String(err)});
  }
}

function doPost(e) {
  try {
    const body = JSON.parse((e && e.postData && e.postData.contents) || "{}");
    if (body.token !== ACCESS_TOKEN) return json_({ok: false, error: "Unauthorized"});

    if (body.action === "fetch_file") {
      const fileId = String(body.fileId || "").trim();
      if (!fileId) return json_({ok: false, error: "Missing fileId"});
      const file = DriveApp.getFileById(fileId);
      const blob = file.getBlob();
      const bytes = blob.getBytes();
      if (bytes.length > 8 * 1024 * 1024) {
        return json_({ok: false, error: "Drive file exceeds 8 MB limit"});
      }
      return json_({
        ok: true,
        name: file.getName(),
        mimeType: blob.getContentType(),
        base64: Utilities.base64Encode(bytes)
      });
    }

    if (body.action !== "send_confirmation") {
      return json_({ok: false, error: "Unsupported action"});
    }
    const to = String(body.to || "").trim();
    if (!to || !to.includes("@")) return json_({ok: false, error: "Participant email address is missing or invalid"});
    const name = String(body.participantName || "Participant").trim();
    const slab = String(body.slab || "UDAAN registration").trim();
    const amount = body.amount ? "₹" + Number(body.amount).toLocaleString("en-IN") : "As per registration";
    const subject = String(body.subject || "UDAAN : HIGH FIVE | Registration Confirmed").trim();
    const textBody = String(
      body.textBody ||
      ("Dear " + name + ",\n\n" +
      "Your payment has been successfully verified by the UDAAN team.\n\n" +
      "We are delighted to confirm your registration for UDAAN : HIGH FIVE.\n\n" +
      "Registration category: " + slab + "\n" +
      "Registration amount: " + amount + "\n" +
      "Registration ID: UDAAN-" + body.registrationId + "\n\n" +
      "Get ready for an incredible experience. We can't wait to welcome you!\n\n" +
      "Warm regards,\nTeam UDAAN : HIGH FIVE")
    );
    const mailOpts = {
      to: to,
      subject: subject,
      body: textBody,
      name: "Team UDAAN : HIGH FIVE"
    };
    if (body.replyTo && String(body.replyTo).includes("@")) {
      mailOpts.replyTo = String(body.replyTo).trim();
    }
    if (body.htmlBody) {
      mailOpts.htmlBody = String(body.htmlBody);
    }
    if (body.attachmentBase64 && body.attachmentName) {
      mailOpts.attachments = [
        Utilities.newBlob(
          Utilities.base64Decode(String(body.attachmentBase64)),
          "application/pdf",
          String(body.attachmentName)
        )
      ];
    }
    MailApp.sendEmail(mailOpts);
    return json_({ok: true, message: "Confirmation email sent"});
  } catch (err) {
    return json_({ok: false, error: String(err)});
  }
}

function json_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
