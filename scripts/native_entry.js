// Loaded by the hourly briefing. Keep the full adapter out of the displayed
// methods. Only immutable code is cached, never market views or report text.
(function entry(source) {
  return env => ({
    async client(pin) {
      if (pin?.commit !== source.commit || pin.run_id !== source.run_id || pin.release !== source.release)
        throw Error('read the client and pin from the same registered entry');
      const slot = 'btc-native-code:' + source.sha256;
      let program = env.load(slot);
      if (typeof program !== 'string' || program.length !== source.length) {
        // Bound the private read by this release's exact UTF-8 byte size.
        // The JS length check below uses UTF-16 units, not the tool budget.
        const r = await env.tools.exec_command({cmd:source.read, login:false,
          workdir:pin.project_dir, max_output_tokens:source.byte_length, yield_time_ms:30000});
        if (r.exit_code !== 0 || r.session_id || !r.output || r.output.length !== source.length)
          throw Error('pinned native adapter unavailable or incomplete. No business request submitted');
        program = r.output;
        const api = eval(program)(env).client(pin);
        env.store(slot,program);
        return api;
      }
      return eval(program)(env).client(pin);
    }
  });
})
