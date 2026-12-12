/**
 * FlowGridLabs front desk -> Google Sheet mirror.
 * Deploy: Extensions > Apps Script > paste > Deploy > Web app
 *   Execute as: Me · Who has access: Anyone
 * Then set Script properties: TOKEN = same value as SHEETS_TOKEN on the server.
 * The server POSTs {token, tab, row} as text/plain. Each tab is created on first use;
 * new columns are appended when a row brings a new key.
 */
function doPost(e) {
  var body = JSON.parse(e.postData.contents || '{}');
  var token = PropertiesService.getScriptProperties().getProperty('TOKEN');
  if (!token || body.token !== token) return out_({ ok: false, error: 'unauthorized' });
  var tab = String(body.tab || 'leads').replace(/[^a-z0-9_]/gi, '').slice(0, 40) || 'leads';
  var row = body.row || {};
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var sh = ss.getSheetByName(tab) || ss.insertSheet(tab);
  var lock = LockService.getScriptLock();
  lock.waitLock(10000);
  try {
    var headers = sh.getLastColumn() ? sh.getRange(1, 1, 1, sh.getLastColumn()).getValues()[0] : [];
    if (headers.indexOf('at') === -1) headers.unshift('at');
    Object.keys(row).forEach(function (k) { if (headers.indexOf(k) === -1) headers.push(k); });
    sh.getRange(1, 1, 1, headers.length).setValues([headers]);
    row.at = new Date();
    sh.appendRow(headers.map(function (h) { return row[h] === undefined ? '' : row[h]; }));
  } finally { lock.releaseLock(); }
  return out_({ ok: true });
}
function out_(o) { return ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON); }
