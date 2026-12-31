# nix-darwin module: the call history backup as a launchd user agent.
#
# The .app bundle (whose main executable IS callhistory-backup.sh) is built in
# the store and installed to a stable path at activation. TCC keys Full Disk
# Access on code identity, so activation also maintains a stable self-signed
# cert (created once, idempotent) and re-signs the app with it every rebuild —
# ONE manual FDA grant (System Settings → Privacy & Security → Full Disk Access
# → the .app) survives every update. The FDA grant is the only manual step.
{ config, lib, pkgs, ... }:

let
  cfg = config.services.callhistory-backup;
  label = "com.alexmiller.callhistory-backup";
  signingIdentity = "callhistory-backup-signing";
  appInstallPath = "/Applications/CallHistoryBackup.app";

  script = pkgs.writeScript "callhistory-backup.sh" (builtins.readFile ../callhistory-backup.sh);
  heartbeatSupplier = pkgs.writeShellScript "callhistory-backup-heartbeat-url" ''
    exec ${pkgs.coreutils}/bin/timeout --kill-after=1 60 ${lib.escapeShellArgs cfg.healthcheckUrlCommand}
  '';

  # TCC evaluates the grant's designated requirement against the PROCESS's main
  # executable. A shebang script as CFBundleExecutable runs as /bin/zsh, which
  # fails that check — grant recorded, access still denied. So the bundle
  # executable is a tiny signed Mach-O that execs the store script; FDA
  # inherits across the exec (same mechanism as notion-finance-sync).
  appBundle = pkgs.runCommandCC "callhistory-backup-app" { } ''
    mkdir -p "$out/Contents/MacOS"
    cp ${../bundle/Info.plist} "$out/Contents/Info.plist"
    cat > stub.c <<EOF
    #include <unistd.h>
    int main(int argc, char **argv) {
      argv[0] = (char *)"${script}";
      execv("${script}", argv);
      return 127;
    }
    EOF
    $CC -O2 -o "$out/Contents/MacOS/callhistory-backup" stub.c
  '';
in
{
  imports = [ ./manual-steps.nix ];
  options.services.callhistory-backup = {
    enable = lib.mkEnableOption "the weekly call history backup agent";

    user = lib.mkOption {
      type = lib.types.str;
      description = "Login user the backup runs as (whose CallHistoryDB is read).";
      example = "alexmiller";
    };

    weekday = lib.mkOption {
      type = lib.types.int;
      default = 0;
      description = "Weekday the backup fires (0 = Sunday).";
    };

    hour = lib.mkOption {
      type = lib.types.int;
      default = 5;
      description = "Hour (0-23, local time) the backup fires.";
    };

    minute = lib.mkOption {
      type = lib.types.int;
      default = 5;
      description = "Minute the backup fires.";
    };

    installWhatsApp = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Install WhatsApp (homebrew cask) and keep it running as a linked
        companion device, so its CallHistory.sqlite — the only store anywhere
        with third-party call durations — stays synced for the weekly
        snapshot (the script captures it automatically when present).
        One-time manual step: link the device via QR (WhatsApp on this
        machine → iPhone → Settings → Linked Devices).
      '';
    };

    backupDir = lib.mkOption {
      type = lib.types.str;
      default = "/Users/${cfg.user}/Library/Application Support/callhistory-backup/snapshots";
      defaultText = lib.literalExpression ''"/Users/''${user}/Library/Application Support/callhistory-backup/snapshots"'';
      description = "Folder that receives one dated folder per run.";
    };

    postRun = lib.mkOption {
      type = lib.types.str;
      default = "";
      description = ''
        Shell command run after each snapshot, with CHB_BACKUP_DIR set, e.g. to
        upload the files and remove the local copies. A failure fails the run
        and withholds the heartbeat.
      '';
    };

    healthcheckUrlCommand = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Optional argv returning this backup's private heartbeat URL. Keep the URL out of argv and out of the Nix store.";
    };
  };

  config = lib.mkIf cfg.enable {
    homebrew = lib.mkIf cfg.installWhatsApp {
      enable = true;
      casks = [ "whatsapp" ];
    };

    # Keep WhatsApp running in the login session so it continuously syncs
    # call history from the iPhone between weekly snapshots.
    launchd.user.agents.whatsapp-keepalive = lib.mkIf cfg.installWhatsApp {
      serviceConfig = {
        Label = "com.alexmiller.whatsapp-keepalive";
        ProgramArguments = [
          "/bin/sh" "-c"
          "/usr/bin/pgrep -x WhatsApp >/dev/null || /usr/bin/open -ga WhatsApp"
        ];
        RunAtLoad = true;
        StartInterval = 3600;
      };
    };

    system.activationScripts.postActivation.text = lib.mkAfter ''
      # Stable self-signed signing cert (one-time, idempotent). A stable cert
      # => stable designated requirement => the FDA grant persists across rebuilds.
      if ! /usr/bin/security find-certificate -c ${signingIdentity} /Library/Keychains/System.keychain >/dev/null 2>&1; then
        echo "creating code-signing identity ${signingIdentity} (one-time)..."
        _t="$(/usr/bin/mktemp -d)"
        /usr/bin/printf '[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n[dn]\nCN=%s\n[v3]\nbasicConstraints=critical,CA:false\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=critical,codeSigning\n' ${signingIdentity} > "$_t/req.cnf"
        /usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -keyout "$_t/key.pem" -out "$_t/cert.pem" -config "$_t/req.cnf"
        # non-empty p12 password: `security` rejects empty-password PKCS12
        /usr/bin/openssl pkcs12 -export -inkey "$_t/key.pem" -in "$_t/cert.pem" -out "$_t/id.p12" -passout pass:chb-signing-p12
        /usr/bin/security import "$_t/id.p12" -k /Library/Keychains/System.keychain -P chb-signing-p12 -T /usr/bin/codesign -A
        /bin/rm -rf "$_t"
      fi

      echo "installing ${appInstallPath}..."
      /bin/rm -rf ${appInstallPath}
      /bin/cp -R ${appBundle} ${appInstallPath}
      /bin/chmod -R u+w ${appInstallPath}
      /usr/bin/codesign --force --identifier ${label} --sign ${signingIdentity} ${appInstallPath}
    '';

    launchd.user.agents.callhistory-backup = {
      serviceConfig = {
        Label = label;
        ProgramArguments = [ "${appInstallPath}/Contents/MacOS/callhistory-backup" ];
        # Changes with the app, so the plist changes too and the switch reloads the
        # agent; that makes macOS re-register the new signature before the next
        # launch instead of killing it with a Launch Constraint Violation.
        EnvironmentVariables = { APP_BUNDLE_SOURCE = "${appBundle}"; CHB_BACKUP_DIR = cfg.backupDir; }
          // lib.optionalAttrs (cfg.postRun != "") { CHB_POST_RUN = cfg.postRun; } // lib.optionalAttrs cfg.installWhatsApp { CHB_EXPECT_WHATSAPP = "1"; }
          // lib.optionalAttrs (cfg.healthcheckUrlCommand != [ ]) {
            CHB_HEALTHCHECK_URL_COMMAND = toString heartbeatSupplier;
          };
        # Wall-clock anchored; a slot missed while asleep/off fires once on wake.
        StartCalendarInterval = [ { Weekday = cfg.weekday; Hour = cfg.hour; Minute = cfg.minute; } ];
        RunAtLoad = false;
        StandardOutPath = "/Users/${cfg.user}/Library/Logs/callhistory-backup.log";
        StandardErrorPath = "/Users/${cfg.user}/Library/Logs/callhistory-backup.log";
        ProcessType = "Background";
      };
    };
  };
}
