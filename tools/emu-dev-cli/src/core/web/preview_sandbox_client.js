// Copyright 2026 The Android Open Source Project
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

/* global WHATWG_SANDBOX_SPEC */
(function (rootScope) {
  "use strict";

  const BASE64_ALPHABET =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  const NS_HTML = "HTML";
  const NS_SVG = "SVG";
  const NS_MATHML = "MATHML";
  const INT_NONE = "NONE";
  const INT_HTML = "HTML_INTEGRATION";
  const INT_MATHML_TEXT = "MATHML_TEXT_INTEGRATION";

  const LT = "\x3c";
  const GT = "\x3e";
  const COMMENT_OPEN = LT + "!" + "--";
  const COMMENT_STUB = COMMENT_OPEN + "--" + GT;
  const CDATA_OPEN = LT + "![CDATA[";
  const CDATA_CLOSE = "]]" + GT;

  const BAD_ATTR_CHARS = new Set([
    "\t", "\n", "\x0c", "\r", " ", "\"", "'", "/", "=", LT, GT, "\x00",
  ]);
  const TAG_TERM_CHARS = new Set(["\t", "\n", "\x0c", " ", "/", GT]);
  const MD_ESCAPE_CHARS = new Set(Array.from("\\`*_{}[]()#+-.!~|" + LT + GT));
  const ASCII_WS_TRIM_RE = /^[ \t\n\f\r]+|[ \t\n\f\r]+$/g;
  const HEX_RE = /^[0-9a-fA-F]$/;
  const CHAR_REF_RE = /&(?:#[xX]([0-9a-fA-F]+);?|#([0-9]+);?|([a-zA-Z]+);)/g;
  const CSS_HEX_RE = /\\([0-9a-fA-F]{1,6})[ \t\n]?|\\([^\n])/g;
  const CSS_URL_PREFIX_RE = /url\s*\(/i;
  const CONTROL_WS_RE = /[\x00-\x20]+/g;
  const FENCE_RE = /^ {0,3}(`{3,}|~{3,})[ \t]*([^\s`~]*)[ \t]*$/;
  const LANG_RE = /^[A-Za-z0-9_+-]+$/;
  const HEADING_RE = /^ {0,3}(#{1,6})(?:[ \t]+(.*?)(?:[ \t]+#+)?)?[ \t]*$/;
  const HR_RE = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/;
  const QUOTE_RE = /^ {0,3}\x3e[ \t]?(.*)$/;
  const UL_RE = /^ {0,3}[-*+][ \t]+(.*)$/;
  const OL_RE = /^ {0,3}\d+[.)][ \t]+(.*)$/;
  const TABLE_SEP_RE =
    /^[ \t]*\|?(?:[ \t]*:?-{3,}:?[ \t]*\|)+[ \t]*(?::?-{3,}:?[ \t]*\|?)?[ \t]*$/;
  const HTML_EXTS = new Set([".html", ".htm", ".xhtml"]);
  const SVG_EXTS = new Set([".svg"]);
  const MD_EXTS = new Set([".md", ".markdown", ".mdown"]);

  function openTag(name, attrs, selfClosing) {
    return LT + name + (attrs || "") + (selfClosing ? "/" + GT : GT);
  }

  function closeTag(name) {
    return LT + "/" + name + GT;
  }

  function wrapEl(name, body, attrs) {
    return openTag(name, attrs) + body + closeTag(name);
  }

  // --- Unicode, Base64, & escaping helpers ---

  function sanitizeLoneSurrogates(text) {
    if (!text) return "";
    const cps = Array.from(String(text));
    let dirty = false;
    for (let i = 0; i < cps.length; i += 1) {
      if (cps[i].length === 1) {
        const code = cps[i].charCodeAt(0);
        if (code >= 0xd800 && code <= 0xdfff) {
          cps[i] = "\ufffd";
          dirty = true;
        }
      }
    }
    return dirty ? cps.join("") : String(text);
  }

  function normalizeHtmlInput(text) {
    if (!text) return "";
    return sanitizeLoneSurrogates(text)
      .replace(/\r\n/g, "\n")
      .replace(/\r/g, "\n")
      .replace(/\x00/g, "\ufffd");
  }

  function encodeUtf8Base64(text) {
    const safe = sanitizeLoneSurrogates(text == null ? "" : String(text));
    const bytes = new TextEncoder().encode(safe);
    const out = [];
    const n = bytes.length;
    for (let i = 0; i < n; i += 3) {
      const b0 = bytes[i];
      const has1 = i + 1 < n;
      const has2 = i + 2 < n;
      const b1 = has1 ? bytes[i + 1] : 0;
      const b2 = has2 ? bytes[i + 2] : 0;
      const triple = (b0 << 16) | (b1 << 8) | b2;
      out.push(
        BASE64_ALPHABET[(triple >> 18) & 63],
        BASE64_ALPHABET[(triple >> 12) & 63],
        has1 ? BASE64_ALPHABET[(triple >> 6) & 63] : "=",
        has2 ? BASE64_ALPHABET[triple & 63] : "="
      );
    }
    return out.join("");
  }

  function asciiLower(text) {
    let out = "";
    for (let i = 0; i < text.length; i += 1) {
      const code = text.charCodeAt(i);
      out += code >= 65 && code <= 90 ? String.fromCharCode(code + 32) : text[i];
    }
    return out;
  }

  function asciiTrim(text) {
    return String(text).replace(ASCII_WS_TRIM_RE, "");
  }

  function isAsciiAlpha(ch) {
    if (!ch || ch.length !== 1) return false;
    const c = ch.charCodeAt(0);
    return (c >= 65 && c <= 90) || (c >= 97 && c <= 122);
  }

  function isAsciiDigit(ch) {
    if (!ch || ch.length !== 1) return false;
    const c = ch.charCodeAt(0);
    return c >= 48 && c <= 57;
  }

  function escapeHtmlText(text) {
    return String(text)
      .replace(/&/g, "&amp;")
      .replace(/\x3c/g, "&lt;")
      .replace(/\x3e/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function escapeAttrValueRaw(value) {
    return String(value)
      .replace(/"/g, "&quot;")
      .replace(/\x3c/g, "&lt;")
      .replace(/\x3e/g, "&gt;");
  }

  function escapeForeignStyleText(cssText) {
    return String(cssText).replace(/&/g, "&amp;").replace(/\x3c/g, "&lt;");
  }

  function formatWithCommas(num) {
    const rounded = Math.trunc(Number(num));
    const sign = rounded < 0 ? "-" : "";
    return sign + String(Math.abs(rounded)).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  }

  function decodeCodePoint(cp) {
    if (cp <= 0 || cp > 0x10ffff || (cp >= 0xd800 && cp <= 0xdfff)) {
      return "\ufffd";
    }
    return String.fromCodePoint(cp);
  }

  function stripLeadingZeros(digits) {
    let i = 0;
    while (i < digits.length && digits[i] === "0") i += 1;
    return digits.slice(i);
  }

  function decodeBasicCharRefs(text, namedRefs) {
    if (!text || text.indexOf("&") === -1) return text;
    return text.replace(CHAR_REF_RE, (full, hexD, decD, named) => {
      if (hexD !== undefined) {
        const trimmed = stripLeadingZeros(hexD);
        if (!trimmed || trimmed.length > 6) return "\ufffd";
        return decodeCodePoint(parseInt(trimmed, 16));
      }
      if (decD !== undefined) {
        const trimmed = stripLeadingZeros(decD);
        if (!trimmed || trimmed.length > 7) return "\ufffd";
        return decodeCodePoint(parseInt(trimmed, 10));
      }
      return Object.prototype.hasOwnProperty.call(namedRefs, named)
        ? namedRefs[named]
        : full;
    });
  }

  function stripControlWs(text) {
    return text.replace(CONTROL_WS_RE, "");
  }

  function compileSpec(rawSpec) {
    return {
      cspPolicy: String(rawSpec.cspPolicy),
      ws: new Set(rawSpec.whitespaceChars),
      foreignRootTags: rawSpec.foreignRootTags,
      voidHtmlElements: new Set(rawSpec.voidHtmlElements),
      htmlScopeElements: new Set(rawSpec.htmlScopeElements),
      svgScopeElements: new Set(rawSpec.svgScopeElements),
      svgHtmlIntegrationPoints: new Set(rawSpec.svgHtmlIntegrationPoints),
      mathmlScopeElements: new Set(rawSpec.mathmlScopeElements),
      mathmlTextIntegrationPoints: new Set(rawSpec.mathmlTextIntegrationPoints),
      mathmlIntegrationExcludedTags: new Set(
        rawSpec.mathmlIntegrationExcludedTags
      ),
      mathmlHtmlIntegrationTag: String(rawSpec.mathmlHtmlIntegrationTag),
      mathmlHtmlIntegrationEncodings: new Set(
        rawSpec.mathmlHtmlIntegrationEncodings
      ),
      foreignBreakoutStartTags: new Set(rawSpec.foreignBreakoutStartTags),
      foreignBreakoutFontTag: String(rawSpec.foreignBreakoutFontTag),
      foreignBreakoutFontAttrs: new Set(rawSpec.foreignBreakoutFontAttrs),
      foreignBreakoutEndTags: new Set(rawSpec.foreignBreakoutEndTags),
      rcdataHtmlTags: new Set(rawSpec.rcdataHtmlTags),
      plaintextHtmlTags: new Set(rawSpec.plaintextHtmlTags),
      scriptHtmlTags: new Set(rawSpec.scriptHtmlTags),
      neutralizedTags: new Set(rawSpec.neutralizedTags),
      strippedActiveTags: new Set(rawSpec.strippedActiveTags),
      rawBodyDiscardedHtmlTags: new Set(rawSpec.rawBodyDiscardedHtmlTags),
      headAllowedHtmlTags: new Set(rawSpec.headAllowedHtmlTags),
      rootHtmlThemeAttributes: Array.from(rawSpec.rootHtmlThemeAttributes),
      rootHtmlThemeAttrRe: new RegExp(rawSpec.rootHtmlThemeAttrPattern),
      linkElements: new Set(rawSpec.linkElements),
      allowedLinkSchemes: Array.from(rawSpec.allowedLinkSchemes),
      externalLinkTarget: String(rawSpec.externalLinkTarget),
      externalLinkRel: String(rawSpec.externalLinkRel),
      svgFragmentUrlAttributes: new Set(rawSpec.svgFragmentUrlAttributes),
      svgSafeFragmentRe: new RegExp(rawSpec.svgSafeFragmentPattern),
      svgPresentationUrlAttributes: new Set(
        rawSpec.svgPresentationUrlAttributes
      ),
      svgSafeUrlFuncRe: new RegExp(rawSpec.svgSafeUrlFuncPattern, "i"),
      droppedAttributes: new Set(rawSpec.droppedAttributes),
      mediaSrcAttributes: new Set(rawSpec.mediaSrcAttributes),
      safeDataImageUriRe: new RegExp(rawSpec.safeDataImageUriPattern, "i"),
      blockedCssFunctions: new Set(rawSpec.blockedCssFunctions),
      blockedCssProperties: new Set(rawSpec.blockedCssProperties),
      namedCharRefs: rawSpec.namedCharRefs,
      svgPreviewCss: String(rawSpec.svgPreviewCss),
      markdownPreviewCss: String(rawSpec.markdownPreviewCss),
      textPreviewCss: String(rawSpec.textPreviewCss),
    };
  }

  function classifyLinkUrl(rawUrl, spec) {
    const decoded = decodeBasicCharRefs(rawUrl, spec.namedCharRefs);
    const compact = stripControlWs(decoded);
    if (!compact || compact.startsWith("//")) return "blocked";
    if (compact.startsWith("#")) return "fragment";
    const lowered = asciiLower(compact);
    for (let i = 0; i < spec.allowedLinkSchemes.length; i += 1) {
      if (lowered.startsWith(spec.allowedLinkSchemes[i])) return "external";
    }
    return "blocked";
  }

  // --- Code-point array slicing utilities ---

  function sliceJoin(cps, start, end) {
    return cps.slice(start, end).join("");
  }

  function findChar(cps, ch, from, limit) {
    const end = limit === undefined ? cps.length : limit;
    for (let i = from; i < end; i += 1) {
      if (cps[i] === ch) return i;
    }
    return -1;
  }

  function findSeq(cps, seqCps, from, limit) {
    const end = (limit === undefined ? cps.length : limit) - seqCps.length;
    for (let i = from; i <= end; i += 1) {
      let ok = true;
      for (let j = 0; j < seqCps.length; j += 1) {
        if (cps[i + j] !== seqCps[j]) {
          ok = false;
          break;
        }
      }
      if (ok) return i;
    }
    return -1;
  }

  function startsWithSeq(cps, at, seqCps) {
    if (at + seqCps.length > cps.length) return false;
    for (let j = 0; j < seqCps.length; j += 1) {
      if (cps[at + j] !== seqCps[j]) return false;
    }
    return true;
  }

  function isAsciiPrefixCi(cps, start, literalLower) {
    const len = literalLower.length;
    if (start + len > cps.length) return false;
    for (let j = 0; j < len; j += 1) {
      if (asciiLower(cps[start + j]) !== literalLower[j]) return false;
    }
    return true;
  }

  // --- CSS Syntax Level 3 & tag-attribute sanitizers ---

  function preprocessCssInput(text) {
    return String(text)
      .replace(/\r\n/g, "\n")
      .replace(/\r/g, "\n")
      .replace(/\x0c/g, "\n")
      .replace(/\x00/g, "\ufffd");
  }

  function unescapeCssToken(text) {
    const pre = preprocessCssInput(text);
    if (pre.indexOf("\\") === -1) return pre;
    return pre.replace(CSS_HEX_RE, (_full, hexPart, lit) => {
      if (hexPart !== undefined) return decodeCodePoint(parseInt(hexPart, 16));
      return lit || "";
    });
  }

  function stripCssComments(text) {
    const out = [];
    let i = 0;
    while (i < text.length) {
      if (text[i] === "/" && i + 1 < text.length && text[i + 1] === "*") {
        const end = text.indexOf("*/", i + 2);
        i = end === -1 ? text.length : end + 2;
      } else {
        out.push(text[i]);
        i += 1;
      }
    }
    return out.join("");
  }

  function isCssIdentChar(ch) {
    return isAsciiAlpha(ch) || isAsciiDigit(ch) ||
      ch === "-" || ch === "_" || ch === "\\";
  }

  function readCssIdent(cps, start) {
    let i = start;
    const n = cps.length;
    const buf = [];
    while (i < n) {
      const ch = cps[i];
      if (ch === "\\") {
        if (i + 1 >= n || cps[i + 1] === "\n") break;
        let j = i + 1;
        const digits = [];
        while (j < n && digits.length < 6 && HEX_RE.test(cps[j])) {
          digits.push(cps[j]);
          j += 1;
        }
        if (digits.length > 0) {
          buf.push(decodeCodePoint(parseInt(digits.join(""), 16)));
          if (j < n && (cps[j] === " " || cps[j] === "\t" || cps[j] === "\n")) {
            j += 1;
          }
          i = j;
        } else {
          buf.push(cps[i + 1]);
          i += 2;
        }
      } else if (isAsciiAlpha(ch) || isAsciiDigit(ch) ||
          ch === "-" || ch === "_") {
        buf.push(ch);
        i += 1;
      } else {
        break;
      }
    }
    return [buf.join(""), i];
  }

  function skipCssWsAndComments(cps, start) {
    const starSlash = ["*", "/"];
    let i = start;
    const n = cps.length;
    while (i < n) {
      if (cps[i] === " " || cps[i] === "\t" || cps[i] === "\n") {
        i += 1;
      } else if (cps[i] === "/" && i + 1 < n && cps[i + 1] === "*") {
        const end = findSeq(cps, starSlash, i + 2);
        i = end === -1 ? n : end + 2;
      } else {
        break;
      }
    }
    return i;
  }

  function consumeCssCall(cps, parenIdx) {
    const starSlash = ["*", "/"];
    let i = parenIdx + 1;
    const n = cps.length;
    let depth = 1;
    let quote = null;
    while (i < n) {
      const ch = cps[i];
      if (quote !== null) {
        if (ch === "\\" && i + 1 < n) {
          i += 2;
          continue;
        }
        if (ch === quote || ch === "\n") quote = null;
        i += 1;
        continue;
      }
      if (ch === "/" && i + 1 < n && cps[i + 1] === "*") {
        const end = findSeq(cps, starSlash, i + 2);
        i = end === -1 ? n : end + 2;
        continue;
      }
      if (ch === "\\" && i + 1 < n) {
        i += 2;
        continue;
      }
      if (ch === "\"" || ch === "'") quote = ch;
      else if (ch === "(") depth += 1;
      else if (ch === ")") {
        depth -= 1;
        if (depth === 0) return i + 1;
      }
      i += 1;
    }
    return n;
  }

  function consumeCssQuoted(cps, start) {
    const quote = cps[start];
    let i = start + 1;
    while (i < cps.length) {
      const ch = cps[i];
      if (ch === "\\" && i + 1 < cps.length) {
        i += 2;
        continue;
      }
      if (ch === "\n") return i;
      if (ch === quote) return i + 1;
      i += 1;
    }
    return cps.length;
  }

  function consumeImportRule(cps, start) {
    const starSlash = ["*", "/"];
    let i = start;
    const n = cps.length;
    let quote = null;
    while (i < n) {
      const ch = cps[i];
      if (quote !== null) {
        if (ch === "\\" && i + 1 < n) {
          i += 2;
          continue;
        }
        if (ch === "\n") return i + 1;
        if (ch === quote) quote = null;
      } else if (ch === "/" && i + 1 < n && cps[i + 1] === "*") {
        const end = findSeq(cps, starSlash, i + 2);
        i = end === -1 ? n : end + 2;
        continue;
      } else if (ch === "\"" || ch === "'") {
        quote = ch;
      } else if (ch === ";" || ch === "\n") {
        return i + 1;
      }
      i += 1;
    }
    return n;
  }

  function sanitizeCssText(cssText, spec) {
    const cps = Array.from(preprocessCssInput(cssText));
    const starSlash = ["*", "/"];
    const out = [];
    const n = cps.length;
    let i = 0;
    while (i < n) {
      const ch = cps[i];
      if (ch === "/" && i + 1 < n && cps[i + 1] === "*") {
        const end = findSeq(cps, starSlash, i + 2);
        out.push(sliceJoin(cps, i, end === -1 ? n : end + 2));
        i = end === -1 ? n : end + 2;
      } else if (ch === "\"" || ch === "'") {
        const end = consumeCssQuoted(cps, i);
        out.push(sliceJoin(cps, i, end));
        i = end;
      } else if (ch === "@") {
        const [ident, after] = readCssIdent(cps, i + 1);
        if (asciiLower(ident) === "import") {
          out.push("/* blocked-import */");
          i = consumeImportRule(cps, after);
        } else {
          out.push(ch);
          i += 1;
        }
      } else if (isCssIdentChar(ch) && (i === 0 || !isCssIdentChar(cps[i - 1]))) {
        const [ident, after] = readCssIdent(cps, i);
        if (after === i) {
          out.push(ch);
          i += 1;
          continue;
        }
        const identL = asciiLower(ident);
        const ws = skipCssWsAndComments(cps, after);
        if (identL === "url" && ws < n && cps[ws] === "(") {
          const callEnd = consumeCssCall(cps, ws);
          const rawCall = sliceJoin(cps, i, callEnd);
          const clean = asciiTrim(unescapeCssToken(stripCssComments(rawCall)));
          out.push(spec.svgSafeUrlFuncRe.test(clean) ? clean : "none");
          i = callEnd;
        } else if (spec.blockedCssFunctions.has(identL) && ws < n &&
            cps[ws] === "(") {
          out.push("none");
          i = consumeCssCall(cps, ws);
        } else if (spec.blockedCssProperties.has(identL) && ws < n &&
            cps[ws] === ":") {
          let j = ws + 1;
          while (j < n && cps[j] !== ";" && cps[j] !== "}" && cps[j] !== "\n") {
            j += 1;
          }
          out.push("/* blocked-prop */");
          i = j < n && cps[j] === ";" ? j + 1 : j;
        } else {
          out.push(sliceJoin(cps, i, after));
          i = after;
        }
      } else {
        out.push(ch);
        i += 1;
      }
    }
    return out.join("").replace(/\x3c/g, "\\3c ");
  }

  function isValidAttrName(name) {
    if (!name) return false;
    const cps = Array.from(name);
    for (let i = 0; i < cps.length; i += 1) {
      if (BAD_ATTR_CHARS.has(cps[i]) || cps[i].codePointAt(0) < 0x20) {
        return false;
      }
    }
    return true;
  }

  function serializeSanitizedAttrs(tagLower, attrs, spec) {
    const seen = new Set();
    const kept = [];
    const isLink = spec.linkElements.has(tagLower);
    let injectExternal = false;

    for (let i = 0; i < attrs.length; i += 1) {
      const [rawName, rawVal] = attrs[i];
      if (!isValidAttrName(rawName)) continue;
      const nameL = asciiLower(rawName);
      if (seen.has(nameL)) continue;
      seen.add(nameL);
      if (nameL.startsWith("on") || spec.droppedAttributes.has(nameL)) continue;
      if (rawVal === null) {
        if (!spec.svgFragmentUrlAttributes.has(nameL) &&
            !spec.mediaSrcAttributes.has(nameL)) {
          kept.push([rawName, null]);
        }
        continue;
      }
      const decoded = decodeBasicCharRefs(rawVal, spec.namedCharRefs);
      if (nameL === "style") {
        kept.push([rawName, sanitizeCssText(decoded, spec)]);
      } else if (isLink && (nameL === "href" || nameL === "xlink:href")) {
        const kind = classifyLinkUrl(rawVal, spec);
        if (kind !== "blocked") {
          if (kind === "external") injectExternal = true;
          kept.push([rawName, asciiTrim(rawVal)]);
        }
      } else if (isLink && (nameL === "target" || nameL === "rel")) {
        continue;
      } else if (spec.svgFragmentUrlAttributes.has(nameL)) {
        const trimmed = asciiTrim(decoded);
        if (spec.svgSafeFragmentRe.test(trimmed)) {
          kept.push([rawName, trimmed]);
        } else if (tagLower === "image" &&
            spec.safeDataImageUriRe.test(trimmed)) {
          kept.push([rawName, stripControlWs(trimmed)]);
        }
      } else if (spec.svgPresentationUrlAttributes.has(nameL)) {
        const inspected = asciiTrim(unescapeCssToken(stripCssComments(decoded)));
        const fnRe = /([a-zA-Z_-][a-zA-Z0-9_-]*)\s*\(/g;
        let hasBlockedFn = false;
        let match;
        while ((match = fnRe.exec(inspected)) !== null) {
          if (spec.blockedCssFunctions.has(asciiLower(match[1]))) {
            hasBlockedFn = true;
            break;
          }
        }
        if (hasBlockedFn) {
          continue;
        }
        if (CSS_URL_PREFIX_RE.test(inspected)) {
          if (spec.svgSafeUrlFuncRe.test(inspected)) {
            kept.push([rawName, inspected]);
          }
        } else {
          kept.push([rawName, rawVal]);
        }
      } else if (spec.mediaSrcAttributes.has(nameL)) {
        const trimmed = asciiTrim(decoded);
        if ((tagLower === "img" || tagLower === "image") && nameL === "src" &&
            spec.safeDataImageUriRe.test(trimmed)) {
          kept.push([rawName, stripControlWs(trimmed)]);
        }
      } else {
        kept.push([rawName, rawVal]);
      }
    }

    if (injectExternal) {
      kept.push(["target", spec.externalLinkTarget]);
      kept.push(["rel", spec.externalLinkRel]);
    }
    return kept
      .map(([k, v]) => v === null ? " " + k : " " + k + "=\"" +
        escapeAttrValueRaw(v) + "\"")
      .join("");
  }

  // --- Stateless WHATWG §13.2.5 scanners ---

  function consumeBogusComment(cps, start) {
    const end = findChar(cps, GT, start);
    return end === -1 ? cps.length : end + 1;
  }

  function consumeHtmlComment(cps, startAfterOpen) {
    let i = startAfterOpen;
    let state = "COMMENT_START";
    while (i < cps.length) {
      const ch = cps[i];
      i += 1;
      if (state === "COMMENT_START") {
        if (ch === GT) return i;
        state = ch === "-" ? "COMMENT_START_DASH" : "COMMENT";
      } else if (state === "COMMENT_START_DASH") {
        if (ch === GT) return i;
        state = ch === "-" ? "COMMENT_END" : "COMMENT";
      } else if (state === "COMMENT") {
        if (ch === "-") state = "COMMENT_END_DASH";
      } else if (state === "COMMENT_END_DASH") {
        state = ch === "-" ? "COMMENT_END" : "COMMENT";
      } else if (state === "COMMENT_END") {
        if (ch === GT) return i;
        if (ch === "!") state = "COMMENT_END_BANG";
        else if (ch !== "-") state = "COMMENT";
      } else {
        if (ch === GT) return i;
        state = ch === "-" ? "COMMENT_END_DASH" : "COMMENT";
      }
    }
    return cps.length;
  }

  function consumeDoctype(cps, startAfterKeyword, ws) {
    let i = startAfterKeyword;
    const n = cps.length;
    let state = "DOCTYPE";
    while (i < n) {
      const ch = cps[i];
      if (state === "DOCTYPE") {
        if (ch === GT) return i + 1;
        if (ws.has(ch)) i += 1;
        state = "BEFORE_DOCTYPE_NAME";
      } else if (state === "BEFORE_DOCTYPE_NAME") {
        if (ws.has(ch)) i += 1;
        else if (ch === GT) return i + 1;
        else {
          i += 1;
          state = "DOCTYPE_NAME";
        }
      } else if (state === "DOCTYPE_NAME") {
        if (ch === GT) return i + 1;
        if (ws.has(ch)) state = "AFTER_DOCTYPE_NAME";
        i += 1;
      } else if (state === "AFTER_DOCTYPE_NAME") {
        if (ws.has(ch)) i += 1;
        else if (ch === GT) return i + 1;
        else if (isAsciiPrefixCi(cps, i, "public")) {
          i += 6;
          state = "AFTER_DOCTYPE_PUBLIC_KEYWORD";
        } else if (isAsciiPrefixCi(cps, i, "system")) {
          i += 6;
          state = "AFTER_DOCTYPE_SYSTEM_KEYWORD";
        } else {
          state = "BOGUS_DOCTYPE";
        }
      } else if (state === "AFTER_DOCTYPE_PUBLIC_KEYWORD" ||
          state === "BEFORE_DOCTYPE_PUBLIC_ID") {
        if (ws.has(ch)) {
          i += 1;
          state = "BEFORE_DOCTYPE_PUBLIC_ID";
        } else if (ch === GT) return i + 1;
        else if (ch === "\"") {
          i += 1;
          state = "DOCTYPE_PUBLIC_ID_DOUBLE";
        } else if (ch === "'") {
          i += 1;
          state = "DOCTYPE_PUBLIC_ID_SINGLE";
        } else state = "BOGUS_DOCTYPE";
      } else if (state === "DOCTYPE_PUBLIC_ID_DOUBLE") {
        i += 1;
        if (ch === GT) return i;
        if (ch === "\"") state = "AFTER_DOCTYPE_PUBLIC_ID";
      } else if (state === "DOCTYPE_PUBLIC_ID_SINGLE") {
        i += 1;
        if (ch === GT) return i;
        if (ch === "'") state = "AFTER_DOCTYPE_PUBLIC_ID";
      } else if (state === "AFTER_DOCTYPE_PUBLIC_ID" ||
          state === "AFTER_DOCTYPE_SYSTEM_KEYWORD") {
        if (ws.has(ch)) i += 1;
        else if (ch === GT) return i + 1;
        else if (ch === "\"") {
          i += 1;
          state = "DOCTYPE_SYSTEM_ID_DOUBLE";
        } else if (ch === "'") {
          i += 1;
          state = "DOCTYPE_SYSTEM_ID_SINGLE";
        } else state = "BOGUS_DOCTYPE";
      } else if (state === "DOCTYPE_SYSTEM_ID_DOUBLE") {
        i += 1;
        if (ch === GT) return i;
        if (ch === "\"") state = "AFTER_DOCTYPE_SYSTEM_ID";
      } else if (state === "DOCTYPE_SYSTEM_ID_SINGLE") {
        i += 1;
        if (ch === GT) return i;
        if (ch === "'") state = "AFTER_DOCTYPE_SYSTEM_ID";
      } else if (state === "AFTER_DOCTYPE_SYSTEM_ID") {
        if (ws.has(ch)) i += 1;
        else if (ch === GT) return i + 1;
        else state = "BOGUS_DOCTYPE";
      } else {
        return consumeBogusComment(cps, i);
      }
    }
    return n;
  }

  function parseTagAttrs(cps, start, ws) {
    const attrs = [];
    let i = start;
    const n = cps.length;
    while (i < n) {
      const ch = cps[i];
      if (ws.has(ch)) {
        i += 1;
        continue;
      }
      if (ch === GT) return [attrs, false, i + 1, true];
      if (ch === "/") {
        if (i + 1 < n && cps[i + 1] === GT) return [attrs, true, i + 2, true];
        i += 1;
        continue;
      }
      const nameStart = i;
      i += 1;
      while (i < n && !ws.has(cps[i]) && cps[i] !== "/" &&
          cps[i] !== "=" && cps[i] !== GT) {
        i += 1;
      }
      const attrName = sliceJoin(cps, nameStart, i);
      while (i < n && ws.has(cps[i])) i += 1;
      if (i >= n) return [attrs, false, n, false];
      if (cps[i] !== "=") {
        attrs.push([attrName, null]);
        continue;
      }
      i += 1;
      while (i < n && ws.has(cps[i])) i += 1;
      if (i >= n) return [attrs, false, n, false];
      const q = cps[i];
      if (q === "\"" || q === "'") {
        i += 1;
        const valStart = i;
        while (i < n && cps[i] !== q) i += 1;
        if (i >= n) return [attrs, false, n, false];
        attrs.push([attrName, sliceJoin(cps, valStart, i)]);
        i += 1;
      } else if (q === GT) {
        attrs.push([attrName, ""]);
        return [attrs, false, i + 1, true];
      } else {
        const valStart = i;
        while (i < n && !ws.has(cps[i]) && cps[i] !== GT) i += 1;
        attrs.push([attrName, sliceJoin(cps, valStart, i)]);
      }
    }
    return [attrs, false, n, false];
  }

  function consumeMatchingCloseTag(cps, start, tagLower, ws) {
    let i = start;
    const n = cps.length;
    const tlen = tagLower.length;
    while (i < n) {
      const lt = findChar(cps, LT, i);
      if (lt === -1) return [sliceJoin(cps, start, n), n, false];
      if (lt + 2 + tlen < n && cps[lt + 1] === "/" &&
          isAsciiPrefixCi(cps, lt + 2, tagLower) &&
          TAG_TERM_CHARS.has(cps[lt + 2 + tlen])) {
        const body = sliceJoin(cps, start, lt);
        const parsed = parseTagAttrs(cps, lt + 2 + tlen, ws);
        return [body, parsed[2], parsed[3]];
      }
      i = lt + 1;
    }
    return [sliceJoin(cps, start, n), n, false];
  }

  function consumeScriptData(cps, start, ws) {
    const commentOpenCps = Array.from(COMMENT_OPEN);
    let i = start;
    const n = cps.length;
    let state = "SCRIPT_DATA";
    let dashes = 0;
    while (i < n) {
      const ch = cps[i];
      if (state === "SCRIPT_DATA") {
        if (ch === LT) {
          if (startsWithSeq(cps, i, commentOpenCps)) {
            state = "SCRIPT_DATA_ESCAPED";
            dashes = 2;
            i += 4;
            continue;
          }
          if (i + 8 < n && cps[i + 1] === "/" &&
              isAsciiPrefixCi(cps, i + 2, "script") &&
              TAG_TERM_CHARS.has(cps[i + 8])) {
            return parseTagAttrs(cps, i + 8, ws)[2];
          }
        }
        i += 1;
      } else if (state === "SCRIPT_DATA_ESCAPED") {
        if (ch === "-") {
          dashes = dashes >= 1 ? 2 : 1;
          i += 1;
        } else if (ch === GT && dashes >= 2) {
          state = "SCRIPT_DATA";
          dashes = 0;
          i += 1;
        } else if (ch === LT) {
          dashes = 0;
          if (i + 8 < n && cps[i + 1] === "/" &&
              isAsciiPrefixCi(cps, i + 2, "script") &&
              TAG_TERM_CHARS.has(cps[i + 8])) {
            return parseTagAttrs(cps, i + 8, ws)[2];
          }
          if (i + 7 < n && isAsciiPrefixCi(cps, i + 1, "script") &&
              TAG_TERM_CHARS.has(cps[i + 7])) {
            state = "SCRIPT_DATA_DOUBLE_ESCAPED";
            i += 8;
            continue;
          }
          i += 1;
        } else {
          dashes = 0;
          i += 1;
        }
      } else if (ch === "-") {
        dashes = dashes >= 1 ? 2 : 1;
        i += 1;
      } else if (ch === GT && dashes >= 2) {
        state = "SCRIPT_DATA";
        dashes = 0;
        i += 1;
      } else if (ch === LT) {
        dashes = 0;
        if (i + 8 < n && cps[i + 1] === "/" &&
            isAsciiPrefixCi(cps, i + 2, "script") &&
            TAG_TERM_CHARS.has(cps[i + 8])) {
          state = "SCRIPT_DATA_ESCAPED";
          i += 9;
          continue;
        }
        i += 1;
      } else {
        dashes = 0;
        i += 1;
      }
    }
    return n;
  }

  function readTagName(cps, start, ws) {
    let j = start;
    while (j < cps.length && !ws.has(cps[j]) && cps[j] !== "/" &&
        cps[j] !== GT) {
      j += 1;
    }
    return [sliceJoin(cps, start, j), j];
  }

  function isEffectiveHtmlContext(stack, tagLower, spec) {
    if (stack.length === 0) return true;
    const top = stack[stack.length - 1];
    if (top.namespace === NS_HTML || top.integrationKind === INT_HTML) {
      return true;
    }
    if (top.integrationKind === INT_MATHML_TEXT) {
      return !spec.mathmlIntegrationExcludedTags.has(tagLower);
    }
    if (top.namespace === NS_MATHML &&
        top.lowerName === spec.mathmlHtmlIntegrationTag &&
        tagLower === "svg") {
      return true;
    }
    return false;
  }

  function firstAttrValue(attrs, targetLower) {
    for (let i = 0; i < attrs.length; i += 1) {
      if (asciiLower(attrs[i][0]) === targetLower) return attrs[i][1];
    }
    return null;
  }

  // --- Decomposed HTML5 stack tokenizer helpers ---

  function createTokenizerState(cps, spec) {
    return {
      cps: cps,
      spec: spec,
      stack: [],
      foreignDepth: 0,
      suppressTextDepth: 0,
      foreignStyleBufs: [],
      headParts: [],
      bodyParts: [],
      bodyOpened: false,
      bodyTagSeen: false,
      rootHtmlAttrs: Object.create(null),
      bodyAttrsStr: "",
    };
  }

  function emitChunk(ctx, chunk, headSafe) {
    if (!chunk) return;
    if (!ctx.bodyOpened && headSafe) ctx.headParts.push(chunk);
    else {
      ctx.bodyOpened = true;
      ctx.bodyParts.push(chunk);
    }
  }

  function emitCommentStub(ctx) {
    if (ctx.foreignStyleBufs.length > 0 || ctx.suppressTextDepth > 0) return;
    emitChunk(ctx, COMMENT_STUB, ctx.stack.length === 0);
  }

  function pushFrame(ctx, frame) {
    ctx.stack.push(frame);
    if (frame.namespace !== NS_HTML) ctx.foreignDepth += 1;
    if (frame.suppressText) ctx.suppressTextDepth += 1;
    if (frame.isForeignStyle) ctx.foreignStyleBufs.push([]);
  }

  function popFrame(ctx) {
    const frame = ctx.stack.pop();
    if (frame.namespace !== NS_HTML) ctx.foreignDepth -= 1;
    if (frame.suppressText) ctx.suppressTextDepth -= 1;
    if (frame.isForeignStyle) {
      const rawCss = ctx.foreignStyleBufs.pop().join("");
      if (rawCss) {
        emitChunk(
          ctx,
          escapeForeignStyleText(sanitizeCssText(rawCss, ctx.spec)),
          false
        );
      }
    }
    if (frame.emitted) emitChunk(ctx, closeTag(frame.rawName), false);
    return frame;
  }

  function popDownTo(ctx, idx) {
    while (ctx.stack.length > idx) popFrame(ctx);
  }

  function popForeignBreakout(ctx) {
    while (ctx.stack.length > 0) {
      const top = ctx.stack[ctx.stack.length - 1];
      if (top.namespace === NS_HTML ||
          top.integrationKind === INT_HTML ||
          top.integrationKind === INT_MATHML_TEXT) {
        break;
      }
      popFrame(ctx);
    }
  }

  function harvestRootHtmlAttrs(ctx, attrs) {
    const spec = ctx.spec;
    const seen = new Set();
    for (let i = 0; i < attrs.length; i += 1) {
      const [rawName, rawVal] = attrs[i];
      const nameL = asciiLower(rawName);
      if (seen.has(nameL)) continue;
      seen.add(nameL);
      if (spec.rootHtmlThemeAttributes.indexOf(nameL) !== -1 &&
          rawVal !== null &&
          !Object.prototype.hasOwnProperty.call(ctx.rootHtmlAttrs, nameL)) {
        const dec = decodeBasicCharRefs(rawVal, spec.namedCharRefs);
        const trimmed = asciiTrim(dec);
        if (trimmed && spec.rootHtmlThemeAttrRe.test(trimmed)) {
          ctx.rootHtmlAttrs[nameL] = trimmed;
        }
      }
    }
  }

  function emitText(ctx, text) {
    if (!text || ctx.suppressTextDepth > 0) return;
    if (ctx.foreignStyleBufs.length > 0) {
      ctx.foreignStyleBufs[ctx.foreignStyleBufs.length - 1].push(
        decodeBasicCharRefs(text, ctx.spec.namedCharRefs)
      );
      return;
    }
    let isWs = true;
    for (const ch of text) {
      if (!ctx.spec.ws.has(ch)) {
        isWs = false;
        break;
      }
    }
    emitChunk(ctx, text, isWs && ctx.stack.length === 0);
  }

  function emitBareLt(ctx) {
    if (ctx.suppressTextDepth > 0) return;
    if (ctx.foreignStyleBufs.length > 0) {
      ctx.foreignStyleBufs[ctx.foreignStyleBufs.length - 1].push(LT);
    } else {
      emitChunk(ctx, "&lt;", false);
    }
  }

  function handleForeignStart(ctx, rawName, tagL, attrs, selfClosing, attrStr) {
    const spec = ctx.spec;
    const ns = ctx.stack[ctx.stack.length - 1].namespace;
    const suppressTag = ctx.foreignStyleBufs.length > 0 ||
      ctx.suppressTextDepth > 0;
    if (!suppressTag) {
      if (selfClosing && tagL === "style") {
        emitChunk(ctx, openTag(rawName, attrStr, false) + closeTag(rawName));
      } else {
        emitChunk(ctx, openTag(rawName, attrStr, selfClosing));
      }
    }
    if (selfClosing) return;
    let kind = INT_NONE;
    let isScope = false;
    if (ns === NS_SVG) {
      if (spec.svgHtmlIntegrationPoints.has(tagL)) kind = INT_HTML;
      isScope = spec.svgScopeElements.has(tagL);
    } else if (ns === NS_MATHML) {
      if (spec.mathmlTextIntegrationPoints.has(tagL)) {
        kind = INT_MATHML_TEXT;
      } else if (tagL === spec.mathmlHtmlIntegrationTag) {
        const enc = firstAttrValue(attrs, "encoding");
        if (enc !== null) {
          const dec = decodeBasicCharRefs(enc, spec.namedCharRefs);
          if (spec.mathmlHtmlIntegrationEncodings.has(asciiLower(dec))) {
            kind = INT_HTML;
          }
        }
      }
      isScope = spec.mathmlScopeElements.has(tagL);
    }
    pushFrame(ctx, {
      namespace: ns,
      lowerName: tagL,
      rawName: rawName,
      integrationKind: kind,
      isScopeMarker: isScope,
      emitted: !suppressTag,
      suppressText: false,
      isForeignStyle: !suppressTag && tagL === "style",
    });
  }

  function findOpenHtmlSelect(ctx) {
    for (let idx = ctx.stack.length - 1; idx >= 0; idx -= 1) {
      const frame = ctx.stack[idx];
      if (frame.namespace !== NS_HTML) return -1;
      if (frame.lowerName === "select") return idx;
      if (frame.isScopeMarker) return -1;
    }
    return -1;
  }

  function handleStartTag(ctx, rawName, attrs, selfClosing, posAfterTag) {
    const spec = ctx.spec;
    const tagL = asciiLower(rawName);
    let htmlCtx = isEffectiveHtmlContext(ctx.stack, tagL, spec);
    const fontBreak = tagL === spec.foreignBreakoutFontTag &&
      attrs.some((a) => spec.foreignBreakoutFontAttrs.has(asciiLower(a[0])));
    if (!htmlCtx && (spec.foreignBreakoutStartTags.has(tagL) || fontBreak)) {
      popForeignBreakout(ctx);
      htmlCtx = true;
    }
    if (spec.neutralizedTags.has(tagL)) {
      emitCommentStub(ctx);
      return posAfterTag;
    }
    if (spec.strippedActiveTags.has(tagL)) {
      emitCommentStub(ctx);
      if (htmlCtx) {
        if (spec.scriptHtmlTags.has(tagL)) {
          return consumeScriptData(ctx.cps, posAfterTag, spec.ws);
        }
        if (spec.plaintextHtmlTags.has(tagL)) return ctx.cps.length;
        if (spec.rawBodyDiscardedHtmlTags.has(tagL)) {
          return consumeMatchingCloseTag(ctx.cps, posAfterTag, tagL, spec.ws)[1];
        }
        return posAfterTag;
      }
      if (!selfClosing) {
        const parentNs = ctx.stack.length > 0
          ? ctx.stack[ctx.stack.length - 1].namespace
          : NS_SVG;
        pushFrame(ctx, {
          namespace: parentNs,
          lowerName: tagL,
          rawName: rawName,
          integrationKind: INT_NONE,
          isScopeMarker: false,
          emitted: false,
          suppressText: true,
          isForeignStyle: false,
        });
      }
      return posAfterTag;
    }
    if (ctx.foreignDepth === 0) {
      if (tagL === "html") {
        harvestRootHtmlAttrs(ctx, attrs);
        return posAfterTag;
      }
      if (tagL === "head") return posAfterTag;
      if (tagL === "body") {
        if (!ctx.bodyTagSeen) {
          ctx.bodyAttrsStr = serializeSanitizedAttrs("body", attrs, spec);
          ctx.bodyTagSeen = true;
        }
        ctx.bodyOpened = true;
        return posAfterTag;
      }
    }
    const attrStr = serializeSanitizedAttrs(tagL, attrs, spec);
    if (!htmlCtx) {
      handleForeignStart(ctx, rawName, tagL, attrs, selfClosing, attrStr);
      return posAfterTag;
    }
    const suppress = ctx.foreignStyleBufs.length > 0 ||
      ctx.suppressTextDepth > 0;
    if (Object.prototype.hasOwnProperty.call(spec.foreignRootTags, tagL)) {
      if (findOpenHtmlSelect(ctx) >= 0) {
        emitCommentStub(ctx);
        return posAfterTag;
      }
      if (!suppress) emitChunk(ctx, openTag(rawName, attrStr, selfClosing));
      if (!selfClosing) {
        pushFrame(ctx, {
          namespace: spec.foreignRootTags[tagL],
          lowerName: tagL,
          rawName: rawName,
          integrationKind: INT_NONE,
          isScopeMarker: false,
          emitted: !suppress,
          suppressText: false,
          isForeignStyle: false,
        });
      }
      return posAfterTag;
    }
    if (tagL === "select" || tagL === "input" ||
        tagL === "keygen" || tagL === "textarea") {
      const selIdx = findOpenHtmlSelect(ctx);
      if (selIdx >= 0) {
        while (ctx.stack.length > selIdx) popFrame(ctx);
        if (tagL === "select") return posAfterTag;
      }
    }
    if (spec.rcdataHtmlTags.has(tagL)) {
      const headOk = spec.headAllowedHtmlTags.has(tagL) &&
        ctx.stack.length === 0;
      const [body, after] = consumeMatchingCloseTag(
        ctx.cps, posAfterTag, tagL, spec.ws
      );
      if (ctx.suppressTextDepth === 0) {
        if (ctx.foreignStyleBufs.length > 0) {
          ctx.foreignStyleBufs[ctx.foreignStyleBufs.length - 1].push(
            decodeBasicCharRefs(body, spec.namedCharRefs)
          );
        } else {
          emitChunk(
            ctx,
            wrapEl(rawName, body.replace(/\x3c/g, "&lt;"), attrStr),
            headOk
          );
        }
      }
      return after;
    }
    if (tagL === "style") {
      const [body, after] = consumeMatchingCloseTag(
        ctx.cps, posAfterTag, "style", spec.ws
      );
      if (ctx.suppressTextDepth === 0) {
        if (ctx.foreignStyleBufs.length > 0) {
          ctx.foreignStyleBufs[ctx.foreignStyleBufs.length - 1].push(body);
        } else {
          emitChunk(
            ctx,
            wrapEl(rawName, sanitizeCssText(body, spec), attrStr),
            ctx.stack.length === 0
          );
        }
      }
      return after;
    }
    if (!suppress) emitChunk(ctx, openTag(rawName, attrStr, false), false);
    if (!spec.voidHtmlElements.has(tagL)) {
      pushFrame(ctx, {
        namespace: NS_HTML,
        lowerName: tagL,
        rawName: rawName,
        integrationKind: INT_NONE,
        isScopeMarker: spec.htmlScopeElements.has(tagL),
        emitted: !suppress,
        suppressText: false,
        isForeignStyle: false,
      });
    }
    return posAfterTag;
  }

  function handleEndTag(ctx, rawName) {
    const spec = ctx.spec;
    const tagL = asciiLower(rawName);
    if (spec.neutralizedTags.has(tagL) || spec.strippedActiveTags.has(tagL)) {
      for (let idx = ctx.stack.length - 1; idx >= 0; idx -= 1) {
        const frame = ctx.stack[idx];
        if (frame.namespace === NS_HTML) break;
        if (frame.lowerName === tagL) {
          popDownTo(ctx, idx);
          break;
        }
        if (frame.isScopeMarker) break;
      }
      emitCommentStub(ctx);
      return;
    }
    if (ctx.foreignDepth === 0) {
      if (tagL === "head") {
        ctx.bodyOpened = true;
        return;
      }
      if (tagL === "body" || tagL === "html") return;
    }
    if (ctx.stack.length > 0 &&
        ctx.stack[ctx.stack.length - 1].namespace !== NS_HTML &&
        ctx.stack[ctx.stack.length - 1].integrationKind === INT_NONE &&
        spec.foreignBreakoutEndTags.has(tagL)) {
      popForeignBreakout(ctx);
    }
    for (let idx = ctx.stack.length - 1; idx >= 0; idx -= 1) {
      const frame = ctx.stack[idx];
      if (frame.lowerName === tagL) {
        popDownTo(ctx, idx);
        return;
      }
      if (frame.isScopeMarker) break;
    }
    const inHtmlOrInt = ctx.stack.length === 0 ||
      ctx.stack[ctx.stack.length - 1].namespace === NS_HTML ||
      ctx.stack[ctx.stack.length - 1].integrationKind === INT_HTML ||
      ctx.stack[ctx.stack.length - 1].integrationKind === INT_MATHML_TEXT;
    if (inHtmlOrInt && spec.foreignBreakoutEndTags.has(tagL)) {
      emitChunk(ctx, closeTag(rawName), false);
      return;
    }
    emitCommentStub(ctx);
  }

  function handleBangDecl(ctx, lt) {
    const cps = ctx.cps;
    if (startsWithSeq(cps, lt, Array.from(COMMENT_OPEN))) {
      emitCommentStub(ctx);
      return consumeHtmlComment(cps, lt + 4);
    }
    if (isAsciiPrefixCi(cps, lt + 2, "doctype")) {
      emitCommentStub(ctx);
      return consumeDoctype(cps, lt + 9, ctx.spec.ws);
    }
    if (startsWithSeq(cps, lt, Array.from(CDATA_OPEN)) &&
        ctx.stack.length > 0 &&
        ctx.stack[ctx.stack.length - 1].namespace !== NS_HTML) {
      const endCd = findSeq(cps, Array.from(CDATA_CLOSE), lt + 9);
      const cdBody = sliceJoin(cps, lt + 9, endCd === -1 ? cps.length : endCd);
      if (ctx.suppressTextDepth === 0) {
        if (ctx.foreignStyleBufs.length > 0) {
          ctx.foreignStyleBufs[ctx.foreignStyleBufs.length - 1].push(cdBody);
        } else {
          emitChunk(ctx, escapeHtmlText(cdBody), false);
        }
      }
      return endCd === -1 ? cps.length : endCd + 3;
    }
    emitCommentStub(ctx);
    return consumeBogusComment(cps, lt + 2);
  }

  function buildSandboxedHtmlWithSpec(rawHtml, spec) {
    const cps = Array.from(normalizeHtmlInput(rawHtml == null ? "" : rawHtml));
    const ctx = createTokenizerState(cps, spec);
    const n = cps.length;
    let i = 0;
    let textStart = 0;
    while (i < n) {
      const lt = findChar(cps, LT, i);
      if (lt === -1) {
        emitText(ctx, sliceJoin(cps, textStart, n));
        break;
      }
      if (lt > textStart) emitText(ctx, sliceJoin(cps, textStart, lt));
      if (lt + 1 >= n) {
        emitBareLt(ctx);
        break;
      }
      const nxt = cps[lt + 1];
      if (nxt === "!") {
        i = handleBangDecl(ctx, lt);
      } else if (nxt === "?") {
        i = consumeBogusComment(cps, lt + 2);
        emitCommentStub(ctx);
      } else if (nxt === "/") {
        if (lt + 2 < n && isAsciiAlpha(cps[lt + 2])) {
          const [rawTag, j] = readTagName(cps, lt + 2, spec.ws);
          const parsed = parseTagAttrs(cps, j, spec.ws);
          if (parsed[3]) handleEndTag(ctx, rawTag);
          i = parsed[2];
        } else if (lt + 2 < n && cps[lt + 2] === GT) {
          i = lt + 3;
          emitCommentStub(ctx);
        } else {
          i = consumeBogusComment(cps, lt + 2);
          emitCommentStub(ctx);
        }
      } else if (isAsciiAlpha(nxt)) {
        const [rawTag, j] = readTagName(cps, lt + 1, spec.ws);
        const [attrs, selfClosing, afterEnd, closed] = parseTagAttrs(
          cps, j, spec.ws
        );
        if (!closed) break;
        i = handleStartTag(ctx, rawTag, attrs, selfClosing, afterEnd);
      } else {
        emitBareLt(ctx);
        i = lt + 1;
      }
      textStart = i;
    }
    while (ctx.stack.length > 0 && ctx.foreignDepth > 0) popFrame(ctx);

    let rootAttrs = "";
    for (let k = 0; k < spec.rootHtmlThemeAttributes.length; k += 1) {
      const attr = spec.rootHtmlThemeAttributes[k];
      if (Object.prototype.hasOwnProperty.call(ctx.rootHtmlAttrs, attr)) {
        rootAttrs += " " + attr + "=\"" +
          escapeAttrValueRaw(ctx.rootHtmlAttrs[attr]) + "\"";
      }
    }
    return (
      openTag("!DOCTYPE html") +
      openTag("html", rootAttrs) +
      openTag("head") +
      openTag("meta", " charset=\"utf-8\"") +
      openTag(
        "meta",
        " http-equiv=\"Content-Security-Policy\" content=\"" +
          spec.cspPolicy + "\""
      ) +
      ctx.headParts.join("") +
      closeTag("head") +
      openTag("body", ctx.bodyAttrsStr) +
      ctx.bodyParts.join("") +
      closeTag("body") +
      closeTag("html")
    );
  }

  // --- Zero-JS Markdown renderer (O(n) bracket/paren precomputation) ---

  function headPrefix(cspPolicy, extraStyle) {
    const styleTag = extraStyle ? wrapEl("style", extraStyle) : "";
    return (
      openTag("!DOCTYPE html") +
      openTag("html") +
      openTag("head") +
      openTag("meta", " charset=\"utf-8\"") +
      openTag(
        "meta",
        " http-equiv=\"Content-Security-Policy\" content=\"" +
          cspPolicy + "\""
      ) +
      styleTag +
      closeTag("head") +
      openTag("body")
    );
  }

  function slugifyHeading(text, seen) {
    const lowered = asciiLower(text);
    const tokens = [];
    let inDash = false;
    for (const ch of lowered) {
      const c = ch.charCodeAt(0);
      if (ch.length === 1 && ((c >= 97 && c <= 122) || (c >= 48 && c <= 57))) {
        tokens.push(ch);
        inDash = false;
      } else if (tokens.length > 0 && !inDash) {
        tokens.push("-");
        inDash = true;
      }
    }
    const base = tokens.join("").replace(/^-+|-+$/g, "");
    if (!base) return "";
    const count = seen[base] || 0;
    seen[base] = count + 1;
    return count === 0 ? base : base + "-" + count;
  }

  function splitTableRow(line) {
    let s = asciiTrim(line);
    if (s.startsWith("|")) s = s.slice(1);
    if (s.endsWith("|")) s = s.slice(0, -1);
    return s.split("|").map((c) => asciiTrim(c));
  }

  function precomputeBracketPairs(cps) {
    const bracketMap = new Map();
    const parenMap = new Map();
    const bStack = [];
    const pStack = [];
    let i = 0;
    while (i < cps.length) {
      const ch = cps[i];
      if (ch === "\\" && i + 1 < cps.length) {
        i += 2;
        continue;
      }
      if (ch === "[") bStack.push(i);
      else if (ch === "]" && bStack.length > 0) bracketMap.set(bStack.pop(), i);
      else if (ch === "(") pStack.push(i);
      else if (ch === ")" && pStack.length > 0) parenMap.set(pStack.pop(), i);
      i += 1;
    }
    return [bracketMap, parenMap];
  }

  function extractDest(cps, openIdx, closeIdx) {
    const inner = asciiTrim(sliceJoin(cps, openIdx + 1, closeIdx));
    const gtIdx = inner.indexOf(GT);
    if (inner.startsWith(LT) && gtIdx !== -1) {
      return asciiTrim(inner.slice(1, gtIdx));
    }
    if (!inner) return "";
    for (let pos = 0; pos < inner.length; pos += 1) {
      const c = inner[pos];
      if (c === " " || c === "\t" || c === "\n" || c === "\f" || c === "\r") {
        return inner.slice(0, pos);
      }
    }
    return inner;
  }

  function resolveInlinedImageEntry(inlinedImages, srcRef) {
    if (!inlinedImages || !srcRef ||
        !Object.prototype.hasOwnProperty.call(inlinedImages, srcRef)) {
      return [null, "uninlined"];
    }
    const candidate = inlinedImages[srcRef];
    if (typeof candidate === "string") {
      return candidate ? [candidate, "ok"] : [null, "uninlined"];
    }
    if (candidate && typeof candidate === "object") {
      const rawUri = candidate.dataUri !== undefined
        ? candidate.dataUri
        : candidate.data_uri;
      const uri = typeof rawUri === "string" && rawUri ? rawUri : null;
      const reason = candidate.reason
        ? String(candidate.reason)
        : (uri !== null ? "ok" : "uninlined");
      return [uri, reason];
    }
    return [null, "uninlined"];
  }

  function formatInlineSpan(
    cps, start, end, spec, inlinedImages, bracketMap, parenMap
  ) {
    const out = [];
    let i = start;
    while (i < end) {
      const ch = cps[i];
      if (ch === "\\" && i + 1 < end && MD_ESCAPE_CHARS.has(cps[i + 1])) {
        out.push(escapeHtmlText(cps[i + 1]));
        i += 2;
      } else if (ch === "`") {
        const close = findChar(cps, "`", i + 1, end);
        if (close !== -1) {
          out.push(wrapEl("code", escapeHtmlText(sliceJoin(cps, i + 1, close))));
          i = close + 1;
        } else {
          out.push("`");
          i += 1;
        }
      } else if (ch === "!" && i + 1 < end && cps[i + 1] === "[") {
        const closeBr = bracketMap.has(i + 1) ? bracketMap.get(i + 1) : -1;
        const openP = closeBr + 1;
        const closeP = closeBr !== -1 && openP < end && cps[openP] === "(" &&
          parenMap.has(openP)
          ? parenMap.get(openP)
          : -1;
        if (closeP !== -1 && closeP < end) {
          const alt = sliceJoin(cps, i + 2, closeBr);
          const srcRef = extractDest(cps, openP, closeP);
          const [uri, reason] = resolveInlinedImageEntry(inlinedImages, srcRef);
          if (uri !== null && spec.safeDataImageUriRe.test(uri)) {
            out.push(openTag(
              "img",
              " class=\"aemu-md-img\" src=\"" + escapeHtmlText(uri) +
                "\" alt=\"" + escapeHtmlText(alt) + "\""
            ));
          } else {
            const badgeReason = uri !== null ? "invalid_data_uri" : reason;
            const label = alt || srcRef || "image";
            out.push(wrapEl(
              "span",
              "[image: " + escapeHtmlText(label) + "]",
              " class=\"aemu-md-img-badge\" data-reason=\"" +
                escapeHtmlText(badgeReason) + "\""
            ));
          }
          i = closeP + 1;
        } else {
          out.push("!");
          i += 1;
        }
      } else if (ch === "[") {
        const closeBr = bracketMap.has(i) ? bracketMap.get(i) : -1;
        const openP = closeBr + 1;
        const closeP = closeBr !== -1 && openP < end && cps[openP] === "(" &&
          parenMap.has(openP)
          ? parenMap.get(openP)
          : -1;
        if (closeP !== -1 && closeP < end) {
          const label = sliceJoin(cps, i + 1, closeBr);
          const href = extractDest(cps, openP, closeP);
          const kind = classifyLinkUrl(href, spec);
          const escLabel = escapeHtmlText(label);
          const escHref = escapeHtmlText(href);
          if (kind === "fragment") {
            out.push(wrapEl("a", escLabel, " href=\"" + escHref + "\""));
          } else if (kind === "external") {
            out.push(wrapEl(
              "a",
              escLabel,
              " href=\"" + escHref + "\" target=\"" +
                spec.externalLinkTarget + "\" rel=\"" +
                spec.externalLinkRel + "\""
            ));
          } else {
            out.push(wrapEl(
              "span",
              escLabel + " (" + escHref + ")",
              " class=\"aemu-md-blocked-link\""
            ));
          }
          i = closeP + 1;
        } else {
          out.push("[");
          i += 1;
        }
      } else if (ch === "*" && i + 1 < end && cps[i + 1] === "*") {
        const close = findSeq(cps, ["*", "*"], i + 2, end);
        if (close !== -1 && close > i + 2) {
          out.push(wrapEl(
            "strong",
            formatInlineSpan(
              cps, i + 2, close, spec, inlinedImages, bracketMap, parenMap
            )
          ));
          i = close + 2;
        } else {
          out.push("*");
          i += 1;
        }
      } else if (ch === "~" && i + 1 < end && cps[i + 1] === "~") {
        const close = findSeq(cps, ["~", "~"], i + 2, end);
        if (close !== -1 && close > i + 2) {
          out.push(wrapEl(
            "del",
            formatInlineSpan(
              cps, i + 2, close, spec, inlinedImages, bracketMap, parenMap
            )
          ));
          i = close + 2;
        } else {
          out.push("~");
          i += 1;
        }
      } else if (ch === "*") {
        const close = findChar(cps, "*", i + 1, end);
        if (close !== -1 && close > i + 1) {
          out.push(wrapEl(
            "em",
            formatInlineSpan(
              cps, i + 1, close, spec, inlinedImages, bracketMap, parenMap
            )
          ));
          i = close + 1;
        } else {
          out.push("*");
          i += 1;
        }
      } else {
        out.push(escapeHtmlText(ch));
        i += 1;
      }
    }
    return out.join("");
  }

  function formatMarkdownInline(text, spec, inlinedImages) {
    const cps = Array.from(text);
    const [bracketMap, parenMap] = precomputeBracketPairs(cps);
    return formatInlineSpan(
      cps, 0, cps.length, spec, inlinedImages, bracketMap, parenMap
    );
  }

  function isMdBlockStarter(lines, idx) {
    const line = lines[idx];
    if (!asciiTrim(line)) return true;
    if (FENCE_RE.test(line) || HEADING_RE.test(line) || HR_RE.test(line) ||
        QUOTE_RE.test(line) || UL_RE.test(line) || OL_RE.test(line)) {
      return true;
    }
    return line.indexOf("|") !== -1 && idx + 1 < lines.length &&
      TABLE_SEP_RE.test(lines[idx + 1]);
  }

  function renderListBlock(lines, start, pattern, tag, spec, inlinedImages) {
    const items = [];
    let i = start;
    while (i < lines.length) {
      const m = pattern.exec(lines[i]);
      if (!m) break;
      items.push(wrapEl("li", formatMarkdownInline(m[1], spec, inlinedImages)));
      i += 1;
    }
    return [wrapEl(tag, items.join("")), i];
  }

  function renderMarkdownBodyHtml(rawMarkdown, spec, inlinedImages) {
    const lines = normalizeHtmlInput(rawMarkdown).split("\n");
    const out = [];
    const slugCounts = Object.create(null);
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!asciiTrim(line)) {
        i += 1;
        continue;
      }
      const fenceM = FENCE_RE.exec(line);
      if (fenceM) {
        const marker = fenceM[1];
        const lang = fenceM[2] || "";
        const bodyLines = [];
        i += 1;
        while (i < lines.length) {
          const cand = asciiTrim(lines[i]);
          if (cand.length >= marker.length &&
              Array.from(cand).every((c) => c === marker[0])) {
            i += 1;
            break;
          }
          bodyLines.push(lines[i]);
          i += 1;
        }
        const cls = LANG_RE.test(lang) ? " class=\"language-" + lang + "\"" : "";
        out.push(wrapEl(
          "pre", wrapEl("code", escapeHtmlText(bodyLines.join("\n")), cls)
        ));
        continue;
      }
      const headingM = HEADING_RE.exec(line);
      if (headingM) {
        const tag = "h" + headingM[1].length;
        const rawTxt = asciiTrim(headingM[2] || "");
        const slug = slugifyHeading(rawTxt, slugCounts);
        out.push(wrapEl(
          tag,
          formatMarkdownInline(rawTxt, spec, inlinedImages),
          slug ? " id=\"" + slug + "\"" : ""
        ));
        i += 1;
        continue;
      }
      if (HR_RE.test(line)) {
        out.push(openTag("hr"));
        i += 1;
        continue;
      }
      if (QUOTE_RE.test(line)) {
        const qLines = [];
        while (i < lines.length) {
          const qm = QUOTE_RE.exec(lines[i]);
          if (!qm) break;
          qLines.push(formatMarkdownInline(qm[1], spec, inlinedImages));
          i += 1;
        }
        out.push(wrapEl(
          "blockquote", wrapEl("p", qLines.join(openTag("br")))
        ));
        continue;
      }
      if (line.indexOf("|") !== -1 && i + 1 < lines.length &&
          TABLE_SEP_RE.test(lines[i + 1])) {
        const headers = splitTableRow(line);
        i += 2;
        const rows = [];
        while (i < lines.length && asciiTrim(lines[i]) &&
            lines[i].indexOf("|") !== -1) {
          rows.push(splitTableRow(lines[i]));
          i += 1;
        }
        const ths = headers
          .map((h) => wrapEl("th", formatMarkdownInline(h, spec, inlinedImages)))
          .join("");
        const trs = rows
          .map((r) => wrapEl("tr", r.map(
            (c) => wrapEl("td", formatMarkdownInline(c, spec, inlinedImages))
          ).join("")))
          .join("");
        out.push(wrapEl(
          "table",
          wrapEl("thead", wrapEl("tr", ths)) + wrapEl("tbody", trs)
        ));
        continue;
      }
      if (UL_RE.test(line)) {
        const [block, nextI] = renderListBlock(
          lines, i, UL_RE, "ul", spec, inlinedImages
        );
        out.push(block);
        i = nextI;
        continue;
      }
      if (OL_RE.test(line)) {
        const [block, nextI] = renderListBlock(
          lines, i, OL_RE, "ol", spec, inlinedImages
        );
        out.push(block);
        i = nextI;
        continue;
      }
      const paraLines = [formatMarkdownInline(line, spec, inlinedImages)];
      i += 1;
      while (i < lines.length && !isMdBlockStarter(lines, i)) {
        paraLines.push(formatMarkdownInline(lines[i], spec, inlinedImages));
        i += 1;
      }
      out.push(wrapEl("p", paraLines.join(openTag("br"))));
    }
    return out.join("");
  }

  function filenameSuffixPosix(filename) {
    const raw = String(filename || "");
    if (!raw || raw.endsWith("/") || raw.endsWith("\\")) return "";
    const base = raw.replace(/\\/g, "/").split("/").pop() || "";
    const dot = base.lastIndexOf(".");
    return dot > 0 ? asciiLower(base.slice(dot)) : "";
  }

  function resolvePreviewKind(filename, mediaType) {
    if (mediaType != null) {
      const mt = asciiLower(asciiTrim(String(mediaType).split(";", 1)[0]));
      if (mt === "html" || mt === "text/html" ||
          mt === "application/xhtml+xml") {
        return "html";
      }
      if (mt === "svg" || mt === "image/svg+xml") return "svg";
      if (mt === "md" || mt === "markdown" || mt === "text/markdown" ||
          mt === "text/x-markdown") {
        return "markdown";
      }
      if (mt === "text" || mt === "txt" || mt === "text/plain") return "text";
      throw new Error(
        "Unsupported preview media_type " + JSON.stringify(mediaType) +
        "; expected 'text/html', 'application/xhtml+xml', 'image/svg+xml', " +
        "'text/markdown', or 'text/plain', or omit mediaType to infer from " +
        "filename."
      );
    }
    const suffix = filenameSuffixPosix(filename);
    if (HTML_EXTS.has(suffix)) return "html";
    if (SVG_EXTS.has(suffix)) return "svg";
    if (MD_EXTS.has(suffix)) return "markdown";
    return "text";
  }

  function createPreviewApi(rawSpec) {
    if (!rawSpec || typeof rawSpec !== "object") {
      throw new Error(
        "createPreviewApi requires a non-null WHATWG_SANDBOX_SPEC object " +
        "(got " + (rawSpec === null ? "null" : typeof rawSpec) + "); pass " +
        "parsed whatwg_sandbox_spec.json or load the " +
        "render_preview_sandbox_js() bundle."
      );
    }
    const spec = compileSpec(rawSpec);

    function buildSandboxedHtmlSrcdoc(rawHtml) {
      return buildSandboxedHtmlWithSpec(rawHtml, spec);
    }

    function buildSandboxedSvgSrcdoc(rawSvg, options) {
      const opts = options || {};
      const filename = opts.filename || "image.svg";
      const safeName = escapeHtmlText(filename);
      const prefix = headPrefix(spec.cspPolicy, spec.svgPreviewCss);
      if (opts.truncated) {
        const sizeNote = opts.sizeBytes != null
          ? " (" + formatWithCommas(opts.sizeBytes) + " bytes)"
          : "";
        return (
          prefix +
          wrapEl(
            "section",
            wrapEl("h2", "SVG preview truncated") +
              wrapEl(
                "p",
                wrapEl("strong", safeName) + sizeNote +
                  " exceeds the bounded preview byte limit, so the image " +
                  "cannot be decoded safely."
              ) +
              wrapEl(
                "p",
                "Switch to " + wrapEl("strong", "Raw Source") +
                  " to inspect the bounded UTF-8 file text."
              ),
            " class=\"aemu-trunc-card\" role=\"status\""
          ) +
          closeTag("body") + closeTag("html")
        );
      }
      return (
        prefix +
        openTag(
          "img",
          " class=\"aemu-svg-preview\" src=\"data:image/svg+xml;base64," +
            encodeUtf8Base64(rawSvg) + "\" alt=\"" + safeName + "\""
        ) +
        closeTag("body") + closeTag("html")
      );
    }

    function buildSandboxedMarkdownSrcdoc(rawMarkdown, options) {
      const opts = options || {};
      const body = renderMarkdownBodyHtml(
        rawMarkdown == null ? "" : String(rawMarkdown),
        spec,
        opts.inlinedImages || null
      );
      return (
        headPrefix(spec.cspPolicy, spec.markdownPreviewCss) +
        body + closeTag("body") + closeTag("html")
      );
    }

    function buildSandboxedPreviewSrcdoc(content, options) {
      const opts = options || {};
      const kind = resolvePreviewKind(opts.filename || "", opts.mediaType);
      if (kind === "html") return buildSandboxedHtmlSrcdoc(content);
      if (kind === "svg") return buildSandboxedSvgSrcdoc(content, opts);
      if (kind === "markdown") return buildSandboxedMarkdownSrcdoc(content, opts);
      const escaped = escapeHtmlText(
        normalizeHtmlInput(content == null ? "" : String(content))
      );
      return (
        headPrefix(spec.cspPolicy, spec.textPreviewCss) +
        wrapEl("pre", escaped) + closeTag("body") + closeTag("html")
      );
    }

    return {
      cspPolicy: spec.cspPolicy,
      spec: rawSpec,
      normalizeHtmlInput: normalizeHtmlInput,
      encodeUtf8Base64: encodeUtf8Base64,
      sanitizeCssText: (cssText) => sanitizeCssText(cssText, spec),
      buildSandboxedHtmlSrcdoc: buildSandboxedHtmlSrcdoc,
      buildSandboxedSvgSrcdoc: buildSandboxedSvgSrcdoc,
      buildSandboxedMarkdownSrcdoc: buildSandboxedMarkdownSrcdoc,
      buildSandboxedPreviewSrcdoc: buildSandboxedPreviewSrcdoc,
    };
  }

  let injectedSpec = null;
  if (typeof WHATWG_SANDBOX_SPEC !== "undefined" && WHATWG_SANDBOX_SPEC) {
    injectedSpec = WHATWG_SANDBOX_SPEC;
  } else if (rootScope && rootScope.WHATWG_SANDBOX_SPEC) {
    injectedSpec = rootScope.WHATWG_SANDBOX_SPEC;
  }

  const exported = injectedSpec
    ? Object.assign(createPreviewApi(injectedSpec), { createPreviewApi })
    : { createPreviewApi: createPreviewApi };

  if (rootScope) rootScope.aemuPreview = exported;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
