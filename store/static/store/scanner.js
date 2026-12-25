/* Times Medical 1D/2D Barcode, QR & GS1 DataMatrix Hardware + Camera Scanner Engine */
(function (window) {
  "use strict";

  function playBeep(success) {
    try {
      var AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      var ctx = new AudioCtx();
      var osc = ctx.createOscillator();
      var gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = success ? 1040 : 320;
      gain.gain.value = 0.08;
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + (success ? 0.09 : 0.18));
    } catch (e) {}
  }

  function lookupScanCode(code) {
    return fetch("/api/scan-lookup/?code=" + encodeURIComponent(code), {
      headers: { "X-Requested-With": "XMLHttpRequest" }
    }).then(function (res) {
      if (!res.ok) throw new Error("Scan lookup failed");
      return res.json();
    });
  }

  /**
   * Initialize hardware 1D/2D keyboard-wedge capture, Web Serial 2D scanner,
   * manual scan input, and live camera 1D/2D BarcodeDetector modal.
   *
   * options: {
   *   inputEl: HTMLInputElement (optional dedicated scan input),
   *   scanBtnEl: HTMLButtonElement (optional trigger button for manual input),
   *   cameraBtnEl: HTMLButtonElement (optional button to open live camera scanner),
   *   serialBtnEl: HTMLButtonElement (optional button to connect USB-COM 2D serial scanner),
   *   statusEl: HTMLElement (optional feedback status element),
   *   onResult: function(apiData, source)
   * }
   */
  function initScanner(options) {
    options = options || {};
    var inputEl = options.inputEl || null;
    var scanBtnEl = options.scanBtnEl || null;
    var cameraBtnEl = options.cameraBtnEl || null;
    var serialBtnEl = options.serialBtnEl || null;
    var statusEl = options.statusEl || null;
    var onResult = typeof options.onResult === "function" ? options.onResult : function () {};

    var lastScanText = "";
    var lastScanTime = 0;

    function setStatus(text, type) {
      if (!statusEl) return;
      statusEl.textContent = text || "";
      statusEl.className = "scanner-feedback" + (type ? " scanner-feedback-" + type : "");
      statusEl.style.display = text ? "block" : "none";
    }

    function handleRawScan(rawCode, source) {
      var code = (rawCode || "").trim();
      if (!code) return;

      // Prevent accidental double-trigger within 500ms for identical camera frame
      var now = Date.now();
      if (source === "camera" && code === lastScanText && now - lastScanTime < 1500) {
        return;
      }
      lastScanText = code;
      lastScanTime = now;

      setStatus("Scanning (" + source + ")...", "info");
      lookupScanCode(code)
        .then(function (data) {
          var matched = data.matched_type !== "none" || (data.parsed && (data.parsed.gtin || data.parsed.batch_number));
          playBeep(matched);
          onResult(data, source, setStatus);
        })
        .catch(function () {
          playBeep(false);
          setStatus("Could not process scanned code. Please try again.", "error");
        });
    }

    // 1. Dedicated scan input box (Enter or button click)
    if (inputEl) {
      inputEl.addEventListener("keydown", function (e) {
        if (e.key === "Enter") {
          e.preventDefault();
          var val = inputEl.value.trim();
          if (val) {
            handleRawScan(val, "scanner-input");
            inputEl.value = "";
          }
        }
      });
    }
    if (scanBtnEl && inputEl) {
      scanBtnEl.addEventListener("click", function () {
        var val = inputEl.value.trim();
        if (val) {
          handleRawScan(val, "manual");
          inputEl.value = "";
        } else {
          inputEl.focus();
        }
      });
    }

    // 2. Global Hardware 1D/2D Keyboard-Wedge Listener
    // Captures rapid scanner bursts (< 65ms inter-key gap, >= 4 chars) anywhere on the page
    var wedgeBuffer = "";
    var wedgeLastTime = 0;
    document.addEventListener("keydown", function (e) {
      var active = document.activeElement;
      // Don't hijack typing inside standard textareas or the dedicated scan input itself
      if (active && (active === inputEl || active.tagName === "TEXTAREA")) {
        return;
      }
      // If user is typing inside a normal input, only intercept if inter-keystroke speed is hardware-burst fast
      var inTextInput = active && (active.tagName === "INPUT" || active.tagName === "SELECT");

      var now = Date.now();
      if (now - wedgeLastTime > 70) {
        wedgeBuffer = "";
      }

      // Support ASCII GS (\x1d) emitted by 2D GS1 DataMatrix hardware scanners (Ctrl + ])
      if (e.ctrlKey && e.key === "]") {
        if (wedgeBuffer.length > 0) {
          e.preventDefault();
          wedgeBuffer += "\x1d";
          wedgeLastTime = now;
        }
        return;
      }

      if (e.key === "Enter" || e.key === "Tab") {
        if (wedgeBuffer.length >= 4 && now - wedgeLastTime <= 80) {
          e.preventDefault();
          var captured = wedgeBuffer;
          wedgeBuffer = "";
          if (inTextInput && active.value && active.value.endsWith(captured)) {
            active.value = active.value.slice(0, active.value.length - captured.length);
          }
          handleRawScan(captured, "hardware-2d-hid");
        } else {
          wedgeBuffer = "";
        }
        return;
      }

      if (e.key && e.key.length === 1 && !e.altKey && !e.metaKey && !e.ctrlKey) {
        wedgeBuffer += e.key;
        wedgeLastTime = now;
      }
    }, true);

    // 3. Web Serial API for USB-COM / RS-232 2D Hardware Scanners
    var serialPort = null;
    if (serialBtnEl) {
      if (!("serial" in navigator)) {
        serialBtnEl.title = "Web Serial requires Chrome or Edge (USB HID 2D keyboard-wedge still works everywhere)";
      }
      serialBtnEl.addEventListener("click", async function () {
        if (!("serial" in navigator)) {
          setStatus("Web Serial is only available in Chrome/Edge. USB HID 2D scanners still work automatically via keyboard-wedge!", "info");
          return;
        }
        try {
          serialPort = await navigator.serial.requestPort();
          await serialPort.open({ baudRate: 9600 });
          serialBtnEl.textContent = "2D Serial Connected";
          serialBtnEl.classList.add("is-connected");
          setStatus("2D Hardware Serial Scanner connected! Ready to scan 1D/2D codes.", "ok");

          var decoder = new TextDecoderStream();
          serialPort.readable.pipeTo(decoder.writable);
          var reader = decoder.readable.getReader();
          var lineBuf = "";

          while (true) {
            var chunk = await reader.read();
            if (chunk.done) break;
            if (chunk.value) {
              lineBuf += chunk.value;
              var lines = lineBuf.split(/[\r\n]+/);
              lineBuf = lines.pop() || "";
              lines.forEach(function (line) {
                if (line.trim()) {
                  handleRawScan(line.trim(), "hardware-2d-serial");
                }
              });
            }
          }
        } catch (err) {
          if (err && err.name !== "NotFoundError") {
            setStatus("Serial scanner disconnected or busy: " + err.message, "error");
          }
        }
      });
    }

    // 4. Live Camera 1D/2D Barcode, QR & DataMatrix Modal
    var activeStream = null;
    var scanTimer = null;

    function closeCameraModal() {
      if (scanTimer) {
        clearInterval(scanTimer);
        scanTimer = null;
      }
      if (activeStream) {
        activeStream.getTracks().forEach(function (t) { t.stop(); });
        activeStream = null;
      }
      var existing = document.getElementById("tm-camera-modal");
      if (existing) existing.remove();
    }

    function openCameraModal() {
      closeCameraModal();
      var modal = document.createElement("div");
      modal.id = "tm-camera-modal";
      modal.className = "scanner-modal-backdrop";
      modal.innerHTML =
        '<div class="scanner-modal">' +
          '<div class="scanner-modal-head">' +
            '<strong>Camera 1D / 2D Scanner (Barcode, QR &amp; DataMatrix)</strong>' +
            '<button type="button" class="btn-archive-sm" id="tm-cam-close">Close</button>' +
          '</div>' +
          '<div class="scanner-video-wrap">' +
            '<video id="tm-cam-video" autoplay playsinline muted></video>' +
            '<div class="scanner-reticle"></div>' +
          '</div>' +
          '<div id="tm-cam-msg" class="scanner-modal-msg">Starting camera...</div>' +
          '<div class="scanner-modal-manual">' +
            '<input type="text" id="tm-cam-fallback" placeholder="Or scan/paste 1D barcode, QR, or GS1 DataMatrix e.g. (01)08901234567890(17)271231(10)LOT1" />' +
            '<button type="button" class="primary-btn" id="tm-cam-submit" style="padding: 8px 12px; font-size: 13px;">Process</button>' +
          '</div>' +
        '</div>';

      document.body.appendChild(modal);

      var closeBtn = document.getElementById("tm-cam-close");
      var videoEl = document.getElementById("tm-cam-video");
      var msgEl = document.getElementById("tm-cam-msg");
      var fallbackInput = document.getElementById("tm-cam-fallback");
      var fallbackBtn = document.getElementById("tm-cam-submit");

      closeBtn.addEventListener("click", closeCameraModal);
      modal.addEventListener("click", function (e) {
        if (e.target === modal) closeCameraModal();
      });

      function submitFallback() {
        var val = fallbackInput.value.trim();
        if (val) {
          closeCameraModal();
          handleRawScan(val, "manual-2d");
        }
      }
      fallbackBtn.addEventListener("click", submitFallback);
      fallbackInput.addEventListener("keydown", function (e) {
        if (e.key === "Enter") {
          e.preventDefault();
          submitFallback();
        }
      });

      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        msgEl.textContent = "Camera access unavailable in this browser. Use a USB/Bluetooth 2D hardware scanner or enter code below.";
        return;
      }

      navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" } })
        .then(function (stream) {
          activeStream = stream;
          videoEl.srcObject = stream;
          if (!("BarcodeDetector" in window)) {
            msgEl.textContent = "Camera preview active, but browser BarcodeDetector API is not enabled. Use a USB/Bluetooth 2D hardware scanner or paste code below.";
            return;
          }
          msgEl.textContent = "Point camera at a 1D Barcode, QR Code, or 2D GS1 DataMatrix...";
          var detector = new window.BarcodeDetector({
            formats: [
              "data_matrix",
              "qr_code",
              "ean_13",
              "ean_8",
              "upc_a",
              "upc_e",
              "code_128",
              "code_39",
              "pdf417",
              "aztec"
            ]
          });
          scanTimer = setInterval(function () {
            if (videoEl.readyState < 2) return;
            detector.detect(videoEl)
              .then(function (barcodes) {
                if (barcodes && barcodes.length > 0) {
                  var raw = barcodes[0].rawValue;
                  if (raw) {
                    closeCameraModal();
                    handleRawScan(raw, "camera");
                  }
                }
              })
              .catch(function () {});
          }, 260);
        })
        .catch(function () {
          msgEl.textContent = "No camera detected or permission denied. You can still use a USB/Bluetooth 2D hardware scanner or enter code below.";
        });
    }

    if (cameraBtnEl) {
      cameraBtnEl.addEventListener("click", openCameraModal);
    }

    return {
      triggerScan: handleRawScan,
      setStatus: setStatus,
      openCamera: openCameraModal
    };
  }

  /**
   * Render a crisp scannable Code-39/visual barcode SVG for invoices/receipts
   * without any external libraries.
   */
  function renderBarcodeSvg(container, text) {
    if (!container || !text) return;
    var CODE39 = {
      "0":"nnnwwnwnn","1":"wnnwnnnnw","2":"nnwwnnnnw","3":"wnwwnnnnn",
      "4":"nnnwwnnnw","5":"wnnwwnnnn","6":"nnwwwnnnn","7":"nnnwnnwnw",
      "8":"wnnwnnwnn","9":"nnwwnnwnn","A":"wnnnnwnnw","B":"nnwnnwnnw",
      "C":"wnwnnwnnn","D":"nnnnwwnnw","E":"wnnnwwnnn","F":"nnwnwwnnn",
      "G":"nnnnnwwnw","H":"wnnnnwwnn","I":"nnwnnwwnn","J":"nnnnwwwnn",
      "K":"wnnnnnnww","L":"nnwnnnnww","M":"wnwnnnnwn","N":"nnnnwnnww",
      "O":"wnnnwnnwn","P":"nnwnwnnwn","Q":"nnnnnnwww","R":"wnnnnnwwn",
      "S":"nnwnnnwwn","T":"nnnnwnwwn","U":"wwnnnnnnw","V":"nwwnnnnnw",
      "W":"wwwnnnnnn","X":"nwnnwnnnw","Y":"wwnnwnnnn","Z":"nwwnwnnnn",
      "-":"nwnnnnwnw",".":"wwnnnnwnn"," ":"nwwnnnwnn","*":"nwnnwnwnn"
    };
    var clean = "*" + String(text).toUpperCase().replace(/[^0-9A-Z\-. ]/g, "") + "*";
    var x = 4;
    var rects = [];
    for (var i = 0; i < clean.length; i++) {
      var pattern = CODE39[clean[i]] || CODE39["-"];
      for (var j = 0; j < pattern.length; j++) {
        var w = pattern[j] === "w" ? 3 : 1;
        if (j % 2 === 0) {
          rects.push('<rect x="' + x + '" y="0" width="' + w + '" height="36" fill="#111111" />');
        }
        x += w;
      }
      x += 1;
    }
    var totalW = x + 4;
    container.innerHTML =
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ' + totalW + ' 36" width="100%" height="36" preserveAspectRatio="xMidYMid meet" role="img" aria-label="Barcode ' + text + '">' +
      rects.join("") +
      '</svg><div style="font-family:monospace;font-size:11px;letter-spacing:0.12em;margin-top:2px;">' + text + '</div>';
  }

  window.TMScanner = {
    init: initScanner,
    lookup: lookupScanCode,
    playBeep: playBeep,
    renderBarcodeSvg: renderBarcodeSvg
  };
})(window);
