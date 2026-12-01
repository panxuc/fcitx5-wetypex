#include <LayerShellQt/Shell>
#include <LayerShellQt/Window>
#include <QApplication>
#include <QByteArray>
#include <QFontMetrics>
#include <QLabel>
#include <QSocketNotifier>
#include <unistd.h>

int main(int argc, char **argv) {
  LayerShellQt::Shell::useLayerShell();
  QApplication app(argc, argv);
  app.setQuitOnLastWindowClosed(false);
  QLabel pill;
  pill.setTextFormat(Qt::PlainText);
  pill.setAlignment(Qt::AlignCenter);
  pill.setWindowFlags(Qt::FramelessWindowHint | Qt::WindowDoesNotAcceptFocus |
                      Qt::WindowTransparentForInput);
  pill.setAttribute(Qt::WA_ShowWithoutActivating);
  pill.setAttribute(Qt::WA_TranslucentBackground);
  pill.setStyleSheet("QLabel { color: white; background: #252525; "
                     "border-radius: 20px; padding: 0 20px; }");
  pill.setFixedHeight(40);
  pill.winId();
  auto *layer = LayerShellQt::Window::get(pill.windowHandle());
  layer->setLayer(LayerShellQt::Window::LayerOverlay);
  layer->setAnchors(LayerShellQt::Window::AnchorBottom);
  layer->setKeyboardInteractivity(
      LayerShellQt::Window::KeyboardInteractivityNone);
  layer->setExclusiveZone(0);
  layer->setMargins(QMargins(0, 0, 0, 48));

  QByteArray pending;
  QSocketNotifier input(STDIN_FILENO, QSocketNotifier::Read, &app);
  QObject::connect(&input, &QSocketNotifier::activated, &app, [&] {
    char chunk[4096];
    const auto count = read(STDIN_FILENO, chunk, sizeof(chunk));
    if (count <= 0) {
      app.quit();
      return;
    }
    pending.append(chunk, int(count));
    while (true) {
      const auto end = pending.indexOf('\n');
      if (end < 0)
        break;
      const auto line = pending.left(end);
      pending.remove(0, end + 1);
      if (line == "hide") {
        pill.hide();
        continue;
      }
      const auto parts = line.split('\t');
      if (parts.size() != 3 || parts[0] != "show")
        continue;
      auto text = QString::fromUtf8(parts[2]);
      if (text.isEmpty()) {
        if (parts[1] == "polishing")
          text = QStringLiteral("正在整理…");
        else if (parts[1] == "recognizing")
          text = QStringLiteral("正在识别…");
        else
          text = QStringLiteral("正在聆听…");
      }
      pill.setText(pill.fontMetrics().elidedText(text, Qt::ElideRight, 410));
      pill.setFixedWidth(
          qBound(120, pill.fontMetrics().horizontalAdvance(pill.text()) + 40,
                 450));
      pill.show();
    }
  });
  return app.exec();
}
