/* Hieq Unicode width provider for xterm.js 5.5.
 * Wraps @xterm/addon-unicode11 and makes VS16 emoji-presentation sequences
 * occupy 2 cells (matching tmux 3.8a): e.g. U+2600 U+FE0F ("sun") is 2 cells,
 * not 1. Without this, xterm clips the emoji to one cell and rows/pane borders
 * drift because tmux lays out those glyphs as double width.
 */
(function(global){
  'use strict';
  function isEmojiVariationBase(cp){
    if(!cp) return false;
    if(cp >= 0x1F000 && cp <= 0x1FAFF) return true;
    if(cp >= 0x2600 && cp <= 0x27BF) return true;
    if(cp >= 0x2300 && cp <= 0x23FF) return true;
    if(cp >= 0x2190 && cp <= 0x21FF) return true;
    if(cp >= 0x2B00 && cp <= 0x2BFF) return true;
    switch(cp){
      case 0x00A9: case 0x00AE: case 0x203C: case 0x2049:
      case 0x2122: case 0x2139: case 0x3030: case 0x303D:
      case 0x3297: case 0x3299: return true;
    }
    return false;
  }
  function HieqUnicodeAddon(){}
  HieqUnicodeAddon.prototype.activate = function(term){
    var core = term && (term._core || term);
    var svc = core && (core.unicodeService || core._unicodeService);
    if(!svc || !svc.register) return;
    var US = svc.constructor;
    if(!US || !US.extractWidth || !US.createPropertyValue) return;
    var base = (svc._providers && (svc._providers['11'] || svc._providers['6'])) || svc._activeProvider;
    if(!base) return;
    var provider = {
      version: 'hieq',
      wcwidth: function(cp){ return base.wcwidth(cp); },
      charProperties: function(cp, prev){
        if(cp === 0xFE0F){
          var prevWidth = prev ? US.extractWidth(prev) : 0;
          if(prev && prevWidth > 0){
            var prevCp = US.extractCharKind(prev);
            if(isEmojiVariationBase(prevCp)){
              return US.createPropertyValue(prevCp, 2, true);
            }
            return US.createPropertyValue(prevCp, 1, false);
          }
          return US.createPropertyValue(cp, 1, false);
        }
        var w = base.wcwidth(cp);
        var join = (w === 0 && prev !== 0);
        if(join){
          var pw = US.extractWidth(prev);
          if(pw === 0) join = false;
          else if(pw > w) w = pw;
        }
        return US.createPropertyValue(cp, w, join);
      }
    };
    svc.register(provider);
    try{ svc.activeVersion = 'hieq'; }catch(e){}
  };
  HieqUnicodeAddon.prototype.dispose = function(){};
  global.HieqUnicodeAddon = HieqUnicodeAddon;
})(typeof self !== 'undefined' ? self : this);
