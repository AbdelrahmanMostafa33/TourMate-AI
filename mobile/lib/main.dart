import 'package:firebase_core/firebase_core.dart';
import 'package:material_ui/material_ui.dart';
import 'package:flutter_stripe/flutter_stripe.dart';
import 'package:tourmate/firebase_options.dart';
import 'app/app.dart';
import 'core/network/api_config.dart';
import 'core/network/service_locator.dart';

void main() async {
  WidgetsFlutterBinding.ensureInitialized();

  // Load persisted API URL override so Dio starts with the correct base URL.
  await ApiConfig.init();

  await Firebase.initializeApp(
    options: DefaultFirebaseOptions.currentPlatform,
  );

  await setupLocator();

  // The mobile app only receives Stripe's publishable key. Keep the secret
  // key in backend/.env and pass this key at build/run time with --dart-define.
  const stripePublishableKey = String.fromEnvironment(
    'STRIPE_PUBLISHABLE_KEY',
  );
  if (stripePublishableKey.isNotEmpty) {
    Stripe.publishableKey = stripePublishableKey;
    await Stripe.instance.applySettings();
  }

  runApp(const MyApp());
}
