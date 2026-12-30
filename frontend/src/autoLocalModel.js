// "Automatic, local only": Mucaro picks an installed model that runs on this device. The service never routes a
// message sent with allow_live off to a remote provider (backend/tests/test_auto_local_model.py), so every message
// sent with this choice says so, whatever the saved defaults hold.
export const AUTO_LOCAL_PROVIDER = "builtin_engine";

/** The choice itself. Consent, connectors and proposed actions given to another model do not carry over. */
export const autoLocalModel = () => ({
  model_provider: AUTO_LOCAL_PROVIDER,
  model_name: null,
  allow_live: false,
  agent: false,
  vision: false,
  connectors: [],
});

/**
 * True for the built-in engine with no model named and proposed actions off. With them on, the model may propose a web
 * search or a connector that leaves the device, so that chat is not called local only.
 */
export const isAutoLocal = (model) => model?.model_provider === AUTO_LOCAL_PROVIDER && !model.model_name && !model.agent;

/** Options for one message: the saved defaults, then the chat's model. Automatic also closes both ways off it. */
export function modelSendOptions(defaults, model) {
  const options = { ...defaults, ...model };
  return isAutoLocal(model) ? { ...options, allow_live: false, allow_mock_fallback: false } : options;
}
