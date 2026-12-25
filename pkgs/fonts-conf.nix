{
  pkgs,
  extraConfig ? "",
  rejectAndroidSpecialty ? true,
  enableOfficeFallbacks ? true,
}:

let
  inherit (pkgs) lib;
  indent2 =
    s:
    lib.concatStringsSep "\n" (map (l: if l == "" then "" else "  " + l) (lib.splitString "\n" s));
  rejectBlock = lib.optionalString rejectAndroidSpecialty (
    indent2 ''
      <!-- Reject Android specialty/clock/small-caps fonts so missing-font fallbacks never render ALL CAPS or clock glyphs. -->
      <selectfont>
        <rejectfont>
          <glob>/usr/share/fonts/android/CarroisGothicSC*</glob>
          <glob>/usr/share/fonts/android/AndroidClock*</glob>
          <glob>/usr/share/fonts/android/Clockopia*</glob>
          <glob>/usr/share/fonts/android/ComingSoon*</glob>
          <glob>/usr/share/fonts/android/DancingScript*</glob>
          <pattern>
            <patelt name="family"><string>Carrois Gothic SC</string></patelt>
          </pattern>
        </rejectfont>
      </selectfont>
    ''
  );
  officeBlock = lib.optionalString enableOfficeFallbacks (
    indent2 ''
      <!-- Metric-compatible and Android fallbacks for common Windows Office fonts. -->
      <alias binding="same">
        <family>Calibri</family>
        <accept>
          <family>Carlito</family>
          <family>Noto Sans</family>
          <family>Roboto</family>
          <family>Noto Sans CJK SC</family>
        </accept>
      </alias>
      <alias binding="same">
        <family>Cambria</family>
        <accept>
          <family>Caladea</family>
          <family>Noto Serif</family>
          <family>Noto Serif CJK SC</family>
        </accept>
      </alias>
      <alias binding="same">
        <family>Arial</family>
        <accept>
          <family>Liberation Sans</family>
          <family>Noto Sans</family>
          <family>Roboto</family>
          <family>Noto Sans CJK SC</family>
        </accept>
      </alias>
      <alias binding="same">
        <family>Helvetica</family>
        <accept>
          <family>Liberation Sans</family>
          <family>Noto Sans</family>
          <family>Roboto</family>
          <family>Noto Sans CJK SC</family>
        </accept>
      </alias>
      <alias binding="same">
        <family>Times New Roman</family>
        <accept>
          <family>Liberation Serif</family>
          <family>Noto Serif</family>
          <family>Noto Serif CJK SC</family>
        </accept>
      </alias>
      <alias binding="same">
        <family>Times</family>
        <accept>
          <family>Liberation Serif</family>
          <family>Noto Serif</family>
          <family>Noto Serif CJK SC</family>
        </accept>
      </alias>
      <alias binding="same">
        <family>Courier New</family>
        <accept>
          <family>Liberation Mono</family>
          <family>DejaVu Sans Mono</family>
          <family>Droid Sans Mono</family>
          <family>Noto Sans Mono</family>
          <family>Noto Sans Mono CJK SC</family>
        </accept>
      </alias>
      <alias binding="same">
        <family>Courier</family>
        <accept>
          <family>Liberation Mono</family>
          <family>DejaVu Sans Mono</family>
          <family>Droid Sans Mono</family>
          <family>Noto Sans Mono</family>
          <family>Noto Sans Mono CJK SC</family>
        </accept>
      </alias>
    ''
  );
  extraBlock = lib.optionalString (extraConfig != "") "\n${extraConfig}";
in
pkgs.writeText "oronix-fonts.conf" ''
  <?xml version="1.0"?>
  <!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
  <fontconfig>
    <dir>/usr/share/fonts/android</dir>
    <dir>~/.nix-profile/share/fonts</dir>
    <dir>~/.local/state/oronix/runtime/share/fonts</dir>
    <dir>/root/.nix-profile/share/fonts</dir>
    <dir>/root/.local/state/oronix/runtime/share/fonts</dir>
    <dir>/usr/share/fonts</dir>
    <dir>/root/.local/share/fonts</dir>
    <dir prefix="xdg">fonts</dir>
    <cachedir prefix="xdg">fontconfig</cachedir>
    <cachedir>/root/.cache/fontconfig</cachedir>
    <include ignore_missing="yes">${pkgs.fontconfig.out}/etc/fonts/conf.d</include>
  ${rejectBlock}${officeBlock}  <!-- Strong-bind generic families so fontconfig picks Latin + SC instead of defaulting to CJK KR. -->
    <match target="pattern">
      <test qual="any" name="family"><string>sans-serif</string></test>
      <edit name="family" mode="prepend" binding="strong">
        <string>Noto Sans</string>
        <string>Roboto</string>
        <string>Noto Sans CJK SC</string>
      </edit>
    </match>
    <match target="pattern">
      <test qual="any" name="family"><string>serif</string></test>
      <edit name="family" mode="prepend" binding="strong">
        <string>Noto Serif</string>
        <string>Noto Serif CJK SC</string>
      </edit>
    </match>
    <!-- Strong-bind monospace families so LANG=zh_CN does not promote proportional Noto Sans CJK SC ahead of them. -->
    <match target="pattern">
      <test qual="any" name="family"><string>monospace</string></test>
      <edit name="family" mode="prepend" binding="strong">
        <string>JetBrains Mono</string>
        <string>Droid Sans Mono</string>
        <string>Noto Sans Mono</string>
        <string>Noto Sans Mono CJK SC</string>
      </edit>
    </match>
    <alias>
      <family>monospace</family>
      <prefer>
        <family>Noto Sans CJK SC</family>
      </prefer>
    </alias>${extraBlock}
  </fontconfig>
''
