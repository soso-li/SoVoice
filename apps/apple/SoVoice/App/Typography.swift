import UIKit

@MainActor
enum Typography {
    static func font(size: CGFloat, bold: Bool = false, italic: Bool = false, serif: Bool = false) -> UIFont {
        let weight = bold ? "Bold" : "Regular"
        let latinStyle = italic ? (bold ? "BoldIt" : "It") : weight
        let latin = (serif ? "SourceSerif4-" : "SourceSans3-") + latinStyle
        let chinese = (serif ? "SourceHanSerifCN-" : "SourceHanSansCN-") + weight
        return UIFont(descriptor: UIFontDescriptor(name: latin, size: size).addingAttributes([
            .cascadeList: [UIFontDescriptor(name: chinese, size: size)]
        ]), size: size)
    }

    static func ui(_ style: UIFont.TextStyle) -> UIFont {
        #if targetEnvironment(macCatalyst)
        // Mac text styles run smaller than iPad ones; Chinese stays legible from 12pt.
        let traits = UITraitCollection(traitsFrom: [UITraitCollection(preferredContentSizeCategory: .large),
                                                    UITraitCollection(userInterfaceIdiom: .mac)])
        let size = max(UIFontDescriptor.preferredFontDescriptor(withTextStyle: style, compatibleWith: traits).pointSize, 12)
        #else
        let size = UIFontDescriptor.preferredFontDescriptor(withTextStyle: style,
            compatibleWith: UITraitCollection(preferredContentSizeCategory: .large)).pointSize
        #endif
        return UIFontMetrics(forTextStyle: style).scaledFont(for: font(size: size, bold: style == .headline))
    }

    static func reading(size: CGFloat, bold: Bool = false, italic: Bool = false) -> UIFont {
        UIFontMetrics(forTextStyle: .body).scaledFont(for: font(size: size, bold: bold, italic: italic, serif: true))
    }

    static func configureAppearance() {
        UIBarButtonItem.appearance().setTitleTextAttributes([.font: ui(.body)], for: .normal)
        UINavigationBar.appearance().titleTextAttributes = [.font: ui(.headline)]
    }
}

enum Metrics {
    // Touch needs 44pt targets; a pointer on the Mac works with AppKit-sized controls.
    #if targetEnvironment(macCatalyst)
    static let target: CGFloat = 30
    #else
    static let target: CGFloat = 44
    #endif
}

extension UIButton {
    // On the Mac the app keeps its own button styles (amber primary, outlined secondary, text links)
    // instead of turning every button into an AppKit push button.
    static func styled() -> UIButton {
        let button = UIButton(type: .system)
        button.preferredBehavioralStyle = .pad
        return button
    }
}

extension UITextField {
    // Mac text fields draw no bezel on the app's white cards, so there they get a filled shape instead.
    func applyFieldStyle() {
        #if targetEnvironment(macCatalyst)
        borderStyle = .none
        backgroundColor = WebPalette.background
        layer.cornerRadius = 6
        leftView = UIView(frame: CGRect(x: 0, y: 0, width: 10, height: 1))
        leftViewMode = .always
        #else
        borderStyle = .roundedRect
        #endif
    }
}

extension UIButton.Configuration {
    // The one filled action on a screen: amber with dark text, as on the web.
    @MainActor static func primaryAction(_ title: String) -> Self {
        var configuration = Self.filled()
        configuration.title = title
        configuration.baseBackgroundColor = WebPalette.accent
        configuration.baseForegroundColor = .black
        configuration.cornerStyle = .fixed
        configuration.background.cornerRadius = 6
        configuration.contentInsets = Self.actionInsets(vertical: 13, horizontal: 18)
        configuration.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
            var result = attributes
            result.font = Typography.ui(.headline)
            return result
        }
        return configuration
    }

    private static func actionInsets(vertical: CGFloat, horizontal: CGFloat) -> NSDirectionalEdgeInsets {
        #if targetEnvironment(macCatalyst)
        .init(top: 6, leading: 14, bottom: 6, trailing: 14)
        #else
        .init(top: vertical, leading: horizontal, bottom: vertical, trailing: horizontal)
        #endif
    }

    @MainActor static func secondaryAction(_ title: String) -> Self {
        var configuration = Self.bordered()
        configuration.title = title
        configuration.baseForegroundColor = .label
        configuration.cornerStyle = .fixed
        configuration.background.cornerRadius = 6
        configuration.contentInsets = Self.actionInsets(vertical: 12, horizontal: 16)
        configuration.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
            var result = attributes
            result.font = Typography.ui(.body)
            return result
        }
        return configuration
    }
}

enum ReadingTextSize: Int, CaseIterable {
    case small = 18, standard = 20, large = 22

    var label: String {
        switch self {
        case .small: "小"
        case .standard: "标准"
        case .large: "大"
        }
    }

    static var current: Self {
        get { Self(rawValue: UserDefaults.standard.integer(forKey: "reading-text-size")) ?? .standard }
        set { UserDefaults.standard.set(newValue.rawValue, forKey: "reading-text-size") }
    }
}
