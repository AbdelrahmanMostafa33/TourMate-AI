import 'package:material_ui/material_ui.dart';
import 'app_router.dart';
import 'app_theme.dart';

class MyApp extends StatelessWidget {
  const MyApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'TourMate',
      debugShowCheckedModeBanner: false,
      theme: buildTourMateTheme(),
      builder: (context, child) {
        // Third-party UI packages still using the SDK's legacy Material
        // library need the bridge for theme and localization lookups.
        // ignore: deprecated_member_use
        return MaterialUiCompatibilityBridge(child: child!);
      },
      onGenerateRoute: AppRouter.generateRoute,
      initialRoute: '/',
    );
  }
}
