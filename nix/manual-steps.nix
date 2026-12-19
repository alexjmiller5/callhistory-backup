# Human steps nix cannot perform. Published to the host's `manual.steps` option
# when the consuming configuration declares one (a manual renderer); no-op otherwise.
{ config, lib, options, ... }:
{
  config = lib.optionalAttrs (options ? manual.steps) {
    manual.steps = lib.mkIf config.services.callhistory-backup.enable ({
      callhistory-backup-fda = {
        title = "CallHistoryBackup.app Full Disk Access";
        owner = "callhistory-backup";
        desktop = true;
        body = ''
          System Settings → Privacy & Security → **Full Disk Access** → **\[+]** →
          `/Applications/CallHistoryBackup.app`, toggle on. Activation re-signs the app with the
          same stable certificate every rebuild, so the grant persists. Verify:
          `launchctl kickstart -k gui/$(id -u)/com.alexmiller.callhistory-backup`, then check
          `~/Library/Logs/callhistory-backup.log` for a `backup OK` line (`cannot read` means
          the grant is missing).
        '';
        verify = "grep -q 'backup OK' ~/Library/Logs/callhistory-backup.log";
        redo = "On a replacement Mac.";
      };
    }
    // lib.optionalAttrs config.services.callhistory-backup.installWhatsApp {
      whatsapp-companion = {
        title = "WhatsApp companion device";
        owner = "callhistory-backup";
        desktop = true;
        body = ''
          On this Mac's desktop open WhatsApp, then on the phone: Settings →
          Linked Devices → Link a Device → scan the QR code. The keep-alive agent
          keeps it running; the link holds while the phone comes online every
          14 days.
        '';
      };
    }
    );
  };
}
